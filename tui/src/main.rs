//! korapy-tui: the read-only terminal dashboard (docs/20, T1).
//!
//! Version 1 polls `GET /v1/snapshot` and quits from Home with `q`.
//! This skeleton owns the startup path: flag parsing with the korapy
//! exit codes, the loopback guard, the version check against the
//! built-for pair, one snapshot poll, and the one-line as-of footer
//! proving a real read. T2 owns the full Home panes and motions.

use std::io::IsTerminal;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use korapy_tui::app::{self, App, Effect, Event, Footer};
use korapy_tui::client::{Client, ClientError, SnapshotFetch};
use korapy_tui::constants::{self, BUILT_API_VERSION, POLL_S_DEFAULT};
use korapy_tui::model::VersionDoc;
use korapy_tui::render::{self, footer_line};
use korapy_tui::terminal::{self, TerminalGuard};
use korapy_tui::theme::{self, Theme};
use korapy_tui::words;

/// What `--plain` prints: the Home view, the Agents table with
/// `korapy-tui --plain agents`, one ticket's Log ladder with
/// `korapy-tui --plain log <ref>`, or the selected agent's peek with
/// `korapy-tui --plain peek`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
enum PlainView {
    /// The Home view once as plain lines.
    #[default]
    Home,
    /// The Agents table once as plain lines.
    Agents,
    /// One ticket's Log ladder once as plain lines.
    Log(String),
    /// The selected agent's peek pane once as plain lines: the same
    /// laid-out rows, no box.
    Peek,
    /// One decision's answer choices once as plain lines: the
    /// numbered options with the recommended mark, the discuss and
    /// own-answer rows, and who would act on an answer.
    Choices(String),
}

/// Startup configuration from the version 1 flags.
#[derive(Debug, Clone)]
struct Config {
    addr: String,
    poll_s: u64,
    connect_timeout_s: u64,
    read_timeout_s: u64,
    plain: bool,
    plain_view: PlainView,
    ascii: bool,
    theme: String,
    color: String,
    version: bool,
    help: bool,
    /// `--no-saved-copy`: never read or write the saved copy (shared
    /// machines). The `KORAPY_TUI_NO_SAVED_COPY=1` environment value
    /// disables it the same way.
    no_saved_copy: bool,
    /// `--verbose`: one debug line per ignored saved copy.
    verbose: bool,
}

/// The `--help` text: every version 1 flag, matching `tui/README.md`.
fn help_text() -> String {
    [
        "korapy-tui: the read-only terminal dashboard for `korapy serve`".to_string(),
        String::new(),
        "Usage: korapy-tui [--addr HOST:PORT] [--poll-s SECS] [--plain] [--ascii] [agents | log <ref> | peek | choices <ref>]"
            .to_string(),
        "                   [--theme dark|light|auto] [--color auto|16|256|truecolor]".to_string(),
        "                   [--no-saved-copy] [--verbose] [--version] [--help]".to_string(),
        String::new(),
        "Flags:".to_string(),
        format!(
            "  --addr HOST:PORT  the loopback server to poll (default {})",
            constants::DEFAULT_ADDR
        ),
        format!(
            "  --poll-s SECS     snapshot poll interval in seconds (default {})",
            constants::POLL_S_DEFAULT
        ),
        format!(
            "  --connect-timeout-s SECS  connect timeout in seconds (default {})",
            korapy_tui::client::CONNECT_TIMEOUT_S
        ),
        format!(
            "  --read-timeout-s SECS    read timeout in seconds (default {})",
            korapy_tui::client::READ_TIMEOUT_S
        ),
        "  --plain           print once as plain lines and exit (Home, the".to_string(),
        "                    agents table with `agents`, one ticket's Log".to_string(),
        "                    ladder with `log <ref>`, the selected agent's".to_string(),
        "                    peek with `peek`, one decision's choices with".to_string(),
        "                    `choices <ref>`)".to_string(),
        "  agents            open the Agents screen instead of Home (with".to_string(),
        "                    `--plain`, print its table and exit)".to_string(),
        "  log <ref>         print one ticket's Log ladder and exit (with".to_string(),
        "                    `--plain`; `repo#number`, e.g. `log repo-a#41`)".to_string(),
        "  choices <ref>     print one decision's answer choices and exit".to_string(),
        "                    (with `--plain`; `repo#number`)".to_string(),
        "  peek              with `--plain`, print the selected agent's peek".to_string(),
        "                    rows and exit (no interactive peek screen)".to_string(),
        "  --ascii           use the ASCII glyph set".to_string(),
        "  --theme dark|light|auto".to_string(),
        "                    pick the theme (default auto)".to_string(),
        "  --color auto|16|256|truecolor".to_string(),
        "                    colour depth (default auto: 16 named colours,".to_string(),
        "                    truecolor on COLORTERM=truecolor or 24bit)".to_string(),
        "  --no-saved-copy   never read or write the saved copy".to_string(),
        "  --verbose         one debug line per ignored saved copy".to_string(),
        "  --version         print the crate version and the built-for pair".to_string(),
        "  --help            print this help and exit".to_string(),
        String::new(),
        "Saved copies: after every good snapshot the TUI writes one saved".to_string(),
        "copy per server address under the cache dir, and starts from the".to_string(),
        "last one labelled with its age (`saved copy, 4m`) before the".to_string(),
        "first request answers. `KORAPY_TUI_NO_SAVED_COPY=1` disables".to_string(),
        "every saved-copy read and write (shared machines).".to_string(),
        String::new(),
    ]
    .join("\n")
}

fn parse_timeout(argv: &[String], i: &mut usize, flag: &str) -> Result<u64, String> {
    *i += 1;
    let raw = argv.get(*i).ok_or(format!("missing value for {flag}"))?;
    let value = raw
        .parse::<u64>()
        .map_err(|_| format!("{flag} must be a positive integer, got {raw:?}"))?;
    if value == 0 {
        return Err(format!("{flag} must be a positive integer, got \"0\""));
    }
    Ok(value)
}

fn parse_args(argv: &[String]) -> Result<Config, String> {
    let mut config = Config {
        addr: constants::DEFAULT_ADDR.to_string(),
        poll_s: POLL_S_DEFAULT,
        connect_timeout_s: korapy_tui::client::CONNECT_TIMEOUT_S,
        read_timeout_s: korapy_tui::client::READ_TIMEOUT_S,
        plain: false,
        plain_view: PlainView::Home,
        ascii: false,
        theme: "auto".to_string(),
        color: "auto".to_string(),
        version: false,
        help: false,
        no_saved_copy: false,
        verbose: false,
    };
    let mut i = 1;
    while i < argv.len() {
        match argv[i].as_str() {
            "--addr" => {
                i += 1;
                config.addr = argv.get(i).ok_or("missing value for --addr")?.clone();
            }
            "--poll-s" => {
                config.poll_s = parse_timeout(argv, &mut i, "--poll-s")?;
            }
            "--connect-timeout-s" => {
                config.connect_timeout_s = parse_timeout(argv, &mut i, "--connect-timeout-s")?;
            }
            "--read-timeout-s" => {
                config.read_timeout_s = parse_timeout(argv, &mut i, "--read-timeout-s")?;
            }
            "--plain" => config.plain = true,
            "--ascii" => config.ascii = true,
            "--no-saved-copy" => config.no_saved_copy = true,
            "--verbose" => config.verbose = true,
            "--theme" => {
                i += 1;
                let value = argv.get(i).ok_or("missing value for --theme")?;
                if !["dark", "light", "auto"].contains(&value.as_str()) {
                    return Err(format!("unknown --theme {value:?}"));
                }
                config.theme = value.clone();
            }
            "--color" => {
                i += 1;
                let value = argv.get(i).ok_or("missing value for --color")?;
                if !["auto", "16", "256", "truecolor"].contains(&value.as_str()) {
                    return Err(format!("unknown --color {value:?}"));
                }
                config.color = value.clone();
            }
            "--version" => config.version = true,
            "--help" => config.help = true,
            "agents" => config.plain_view = PlainView::Agents,
            "log" => {
                i += 1;
                let raw = argv
                    .get(i)
                    .ok_or("missing value for log (want repo#number)")?;
                if korapy_tui::logtab::parse_ref(raw).is_none() {
                    return Err(format!("log wants repo#number, got {raw:?}"));
                }
                config.plain_view = PlainView::Log(raw.clone());
            }
            "peek" => config.plain_view = PlainView::Peek,
            "choices" => {
                i += 1;
                let raw = argv
                    .get(i)
                    .ok_or("missing value for choices (want repo#number)")?;
                if korapy_tui::words::ticket_parts(raw).is_none() {
                    return Err(format!("choices wants repo#number, got {raw:?}"));
                }
                config.plain_view = PlainView::Choices(raw.clone());
            }
            other => return Err(format!("unknown flag {other:?}")),
        }
        i += 1;
    }
    // The ladder has no interactive starter: `log` only prints, and
    // the choices have none either.
    if matches!(config.plain_view, PlainView::Log(_)) && !config.plain {
        return Err("log needs --plain".to_string());
    }
    if matches!(config.plain_view, PlainView::Choices(_)) && !config.plain {
        return Err("choices needs --plain".to_string());
    }
    Ok(config)
}

/// Fetch one snapshot and fold the answer into the app state.
/// Returns the follow-up effects: a snapshot carrying a new schema
/// asks for a version re-check, exactly like a worker answer.
fn poll_once(client: &Client, app: &mut App, etag: Option<&str>) -> Vec<Effect> {
    let answer = client.snapshot(etag);
    app.note_fetch(answer)
}

/// Re-read `GET /v1/version` and fold the answer through the pure
/// transition, like a worker answer. One level only: a deeper schema
/// change resolves on the next worker poll. Returns a quit code when
/// a follow-up effect asks to quit.
fn recheck_version(
    client: &Client,
    app: &mut App,
    etag_slot: &Arc<Mutex<Option<String>>>,
    refused: &Arc<AtomicBool>,
) -> Option<i32> {
    let version = client.version().ok();
    let mut quit = None;
    for follow in app::update(app, Event::Version { version }) {
        match follow {
            Effect::FetchSnapshot => {
                let etag = app.etag.clone();
                let _ = poll_once(client, app, etag.as_deref());
                *etag_slot.lock().unwrap() = app.etag.clone();
            }
            Effect::Quit(code) => quit = Some(code),
            // T3 owns peek fetching; a version answer never re-emits
            // a version fetch, and deeper re-checks wait for the next
            // worker poll. A yank, an answer run or a draft never
            // arises here either: only a keypress emits them, and the
            // loop below performs those.
            Effect::FetchPeek { .. }
            | Effect::FetchVersion
            | Effect::FetchTimeline { .. }
            | Effect::Yank(_)
            | Effect::RunAnswer { .. }
            | Effect::RunNudge { .. }
            | Effect::DraftLoad { .. }
            | Effect::DraftSave { .. }
            | Effect::DraftDelete { .. } => {}
        }
    }
    *etag_slot.lock().unwrap() = app.etag.clone();
    refused.store(is_refused(app), Ordering::SeqCst);
    quit
}

/// What the startup `GET /v1/version` said (design 2.4).
enum Startup {
    /// Versions match, or a schema warning is now in the footer.
    Go,
    /// The API major mismatches: the refusal line, also in the footer.
    Refused(String),
    /// The version route answered 401: the wrong-token sentence is
    /// now in the footer, on both paths.
    WrongToken,
    /// The server did not answer.
    Down,
}

/// Run the startup version check, on both the plain and the
/// interactive path: read `GET /v1/version` once and compare
/// against the built-for pair. A match (or a schema warning) folds
/// into the footer; an API mismatch refuses fleet data; a 401 keeps
/// its own footer instead of the down state; a down server stays up
/// in the interactive loop, and in `--plain` the snapshot poll still
/// runs and drives the line (exit 3 only when it fails too).
fn startup_version(client: &Client, app: &mut App) -> Startup {
    match client.version() {
        Ok(doc) => match app::check_version(&doc) {
            app::VersionCheck::ApiMismatch { server_api } => {
                let line = words::api_mismatch_line(BUILT_API_VERSION, server_api);
                app.footer = Some(Footer::ApiMismatch { line: line.clone() });
                Startup::Refused(line)
            }
            _ => {
                app.note_version(&doc);
                Startup::Go
            }
        },
        Err(ClientError::Unauthorized) => {
            app.footer = Some(Footer::WrongToken);
            Startup::WrongToken
        }
        Err(_) => Startup::Down,
    }
}

/// The current epoch second for the 1 Hz ticker. Time is read
/// here, at the seam; `update` stays pure and derives the as-of age
/// from the snapshot's own `now`.
fn unix_now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// The 1 Hz ticker: the wall-clock second ticks into the one channel
/// until the receiver hangs up, and `update` derives the as-of age
/// from the snapshot's own `now`.
fn spawn_ticker(tx: Sender<Event>) -> thread::JoinHandle<()> {
    thread::spawn(move || loop {
        thread::sleep(Duration::from_secs(1));
        if tx
            .send(Event::Tick {
                now_epoch_s: unix_now(),
            })
            .is_err()
        {
            return;
        }
    })
}

/// The cap for the refused version re-check backoff: while the
/// server's version answer stays the same the re-check interval
/// doubles from the poll interval up to one minute, then holds.
const VERSION_BACKOFF_MAX_S: u64 = 60;

/// The refused worker's version re-check state. The 150 ms debounce
/// applies only to a selection change; the version re-check on the
/// refused branch runs at most once per poll interval and backs off
/// while the server's answer stays the same, resetting when the
/// server changes its answer.
#[derive(Debug)]
struct VersionBackoff {
    /// When the next version re-check may go out. The first refused
    /// tick polls at once.
    next: Instant,
    /// The current interval: the poll interval after a changed answer,
    /// doubling per unchanged answer up to the cap.
    interval_s: u64,
    /// A stable fingerprint of the last version answer, so a changed
    /// server answer resets the interval.
    last: Option<String>,
}

/// Whether the refused worker re-checks `GET /v1/version` now. Pure:
/// the re-check rides its own backing-off timer, never the debounce
/// slice and never the selection, so a refused server costs one
/// version call per interval decaying to one per minute. The timer
/// advances only when the answer is folded (see `note_version_seen`),
/// so repeated checks inside the interval stay quiet.
fn version_backoff_due(state: &mut VersionBackoff, now: Instant) -> bool {
    now >= state.next
}

/// Whether a snapshot poll goes out now. Pure: the regular deadline
/// or a manual `r` refetch, so an early wake from any other cause
/// never costs an extra call while the refetch effect always does.
fn snapshot_poll_due(due: Instant, now: Instant, forced: bool) -> bool {
    forced || now >= due
}

/// A stable fingerprint of one version answer: the pair on success,
/// the failure kind otherwise. Ephemeral error text stays out, so a
/// flapping message with the same meaning keeps backing off instead
/// of resetting the interval.
fn version_fingerprint(answer: &Result<VersionDoc, ClientError>) -> String {
    match answer {
        Ok(doc) => format!("ok {} {}", doc.api, doc.schema_version),
        Err(ClientError::Down(_)) => "down".to_string(),
        Err(ClientError::BadSnapshot(_)) => "bad-snapshot".to_string(),
        Err(ClientError::Slow { .. }) => "slow".to_string(),
        Err(ClientError::Warming) => "warming".to_string(),
        Err(ClientError::Unauthorized) => "unauthorized".to_string(),
        Err(ClientError::Misdirected) => "misdirected".to_string(),
        Err(ClientError::UnexpectedNotModified) => "unexpected-304".to_string(),
    }
}

/// Fold one version answer into the backoff. Pure: an unchanged answer
/// doubles the interval up to the cap; a changed answer resets to the
/// poll interval. The next re-check waits out the new interval from
/// the fetch's completion, so a slow server cannot compress the
/// cadence.
fn note_version_seen(state: &mut VersionBackoff, done: Instant, fingerprint: &str, poll_s: u64) {
    if state.last.as_deref() == Some(fingerprint) {
        state.interval_s = state
            .interval_s
            .saturating_mul(2)
            .min(VERSION_BACKOFF_MAX_S);
    } else {
        state.interval_s = poll_s;
    }
    state.last = Some(fingerprint.to_string());
    state.next = done + Duration::from_secs(state.interval_s);
}

/// The saved-copy keeper: the flag, the environment opt-out and the
/// last write time in one place. Nothing reads or writes the file
/// when `--no-saved-copy` or `KORAPY_TUI_NO_SAVED_COPY=1` is set.
struct Saver {
    enabled: bool,
    verbose: bool,
    last: Option<Instant>,
    env: korapy_tui::saved::Env,
}

impl Saver {
    fn new(config: &Config) -> Saver {
        let env = korapy_tui::saved::Env::live();
        Saver {
            enabled: !config.no_saved_copy && !korapy_tui::saved::disabled_from_env(&env),
            verbose: config.verbose,
            last: None,
            env,
        }
    }

    /// Load the valid saved copy for `addr`, if the keeper is enabled.
    /// Every reject reads as no copy; proved-corrupt files are
    /// already deleted by the load.
    fn load(&self, addr: &str, now_epoch_s: u64) -> Option<(korapy_tui::model::Snapshot, u64)> {
        if !self.enabled {
            return None;
        }
        korapy_tui::saved::load(addr, &self.env, now_epoch_s, self.verbose).ok()
    }

    /// Write the saved copy for `addr` after a good snapshot, at most
    /// once every ten seconds. A live snapshot only: the caller calls
    /// this only for events that carried a good snapshot (see
    /// `carried_good_snapshot`), and never while the screen shows the
    /// saved copy, so a failed poll keeps the old build time instead
    /// of re-dating hour-old data as fresh, and the copy never
    /// rewrites itself. The stamp is the data's own age (see
    /// `saved_built_at`), never the clock.
    fn maybe_write(&mut self, addr: &str, app: &App) {
        if !self.enabled || app.is_saved {
            return;
        }
        let Some(snapshot) = app.snapshot.as_ref() else {
            return;
        };
        let now = Instant::now();
        if !korapy_tui::saved::should_write(self.last, now) {
            return;
        }
        let Ok(body) = serde_json::to_value(snapshot) else {
            return;
        };
        let built_at = saved_built_at(snapshot, unix_now());
        match korapy_tui::saved::write(addr, &self.env, &body, built_at) {
            Ok(()) => self.last = Some(now),
            Err(e) if self.verbose => eprintln!("korapy-tui: saved copy write failed: {e}"),
            Err(_) => {}
        }
    }
}

/// The build time a saved copy lands with: the snapshot's own `now`
/// (the same basis the live header's data-as-of age uses), clamped
/// to the clock so a server ahead of us never lands a future-dated
/// copy; the clock when the snapshot names no time. The server keeps
/// serving its last good build under the same ETag while rebuilds
/// fail, so a `NotModified` (or a fresh fetch of an old build)
/// counts as a good snapshot but must keep the data's age, not stamp
/// the clock over it. Pure, so tests pin the stamp without the loop.
fn saved_built_at(snapshot: &korapy_tui::model::Snapshot, clock: u64) -> u64 {
    snapshot
        .fleet_header
        .as_ref()
        .and_then(|header| header.now)
        .map(|now| (now as u64).min(clock))
        .unwrap_or(clock)
}

/// Whether an event carried a good snapshot: a fresh fetch, a 304
/// proving the server still answers, or a startup probe whose first
/// poll answered well. Only such events may refresh the saved copy:
/// a failed poll keeps the old snapshot on screen through
/// `note_unreachable`, and writing then would stamp the hour-old
/// body with a fresh build time, so the next start would show
/// `saved copy, just now` for hour-old data and the age label (the
/// never-mistake-for-live mechanism) would lie. Pure, so the
/// gating test shares it with the loop.
fn carried_good_snapshot(event: &Event) -> bool {
    match event {
        Event::Fetched(Ok(SnapshotFetch::Fresh { .. }))
        | Event::Fetched(Ok(SnapshotFetch::NotModified)) => true,
        Event::Started { fetch, .. } => {
            matches!(
                fetch,
                Some(Ok(SnapshotFetch::Fresh { .. } | SnapshotFetch::NotModified))
            )
        }
        _ => false,
    }
}

/// The startup probe: the blocking version check and the first
/// snapshot poll, off the UI thread. Both answers post in one event
/// in poll order, so the loop folds them exactly like a direct poll
/// (a refusal, a 401 or a warning lands the same way, a down server
/// keeps waiting until the first snapshot poll fails) and paints
/// them in a single frame. A refused major skips the snapshot poll
/// exactly like `run_plain` does, and the sticky guard in
/// `note_fetch` and `update` drops every later snapshot answer, so
/// refused fleet data is never rendered. Keys, resize and redraw
/// work the whole time: nothing here ever runs on the event loop.
fn spawn_startup(tx: Sender<Event>, client: Client) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let version = client.version().ok();
        let refused = version.as_ref().is_some_and(|doc| {
            matches!(
                app::check_version(doc),
                app::VersionCheck::ApiMismatch { .. }
            )
        });
        let fetch = if refused {
            None
        } else {
            Some(client.snapshot(None))
        };
        let _ = tx.send(Event::Started { version, fetch });
    })
}

/// The fetch worker: owns the poll timer and feeds answers into the
/// one channel. While no API refusal holds it polls `GET
/// /v1/snapshot`; while one holds it polls `GET /v1/version` only
/// (design 2.4 step 2), so a refused server is re-read on the
/// version route and never on the snapshot route. A failed snapshot
/// poll retries with a capped backoff (the poll interval doubling
/// to at most the design ceiling, reset on the first success) and
/// never exits the loop. The step comes from the shared helper, so
/// the header counts to the same wait. The ETag has one owner: the slot the main
/// loop mirrors `App.etag` into, which the worker re-reads before
/// every poll, so a manual refetch never leaves the worker sending
/// a stale tag. The refusal flag has one owner too: the main loop
/// mirrors `App`'s sticky footer into it after every event. When the
/// main loop drops the wake sender, the worker exits with it.
/// The worker's fetch inputs: the mirrored peek ask slot, the
/// explicit peek-refresh parking slot, the Log tab's timeline
/// parking slot, the manual-refetch flag, and the wake channel the
/// main loop pings when either slot changes.
struct FetchInputs {
    slot: Arc<Mutex<Option<korapy_tui::peek::PeekTarget>>>,
    refresh: Arc<Mutex<Option<korapy_tui::peek::PeekTarget>>>,
    wake: Receiver<()>,
    refetch: Arc<AtomicBool>,
    timeline_refresh: Arc<Mutex<Option<korapy_tui::logtab::TimelineTarget>>>,
}

fn spawn_fetcher(
    tx: Sender<Event>,
    client: Client,
    poll_s: u64,
    etag_slot: Arc<Mutex<Option<String>>>,
    refused: Arc<AtomicBool>,
    fetch: FetchInputs,
) -> thread::JoinHandle<()> {
    use std::sync::mpsc::RecvTimeoutError;
    thread::spawn(move || {
        // T3: the peek cadence lives here, beside the snapshot poll:
        // the loop wakes on a selection change or an explicit refresh
        // and otherwise re-evaluates after the debounce slice, so a
        // selection change costs one peek call after it rests, a live
        // pane refreshes on its own cadence, and no ask costs zero
        // calls. Every fetch stays gated by its pure due decision, so
        // an early wake never costs an extra call.
        let mut peek_poll = korapy_tui::peek::PeekPoll::default();
        // The first snapshot poll rides step 0 of the shared
        // backoff: the startup probe already polled once directly,
        // so the worker waits out one capped interval before its
        // own first poll. The cap matters: with a slow interval the
        // header counts from the capped step, and the worker must
        // wait that same step, never the bare interval.
        let mut snapshot_due =
            std::time::Instant::now() + Duration::from_secs(constants::retry_interval_s(poll_s, 0));
        // Consecutive snapshot failures: the backoff step the
        // header mirrors, so the two count the same misses.
        let mut fails: u32 = 0;
        // The refused version re-check rides its own backing-off
        // timer, never the debounce tick: without this gate a refused
        // server costs a version GET per wake instead of one per
        // interval decaying to one per minute. The first refused tick
        // polls at once.
        let mut version_backoff = VersionBackoff {
            next: std::time::Instant::now(),
            interval_s: poll_s,
            last: None,
        };
        // No initializer: every pass assigns the wait (the refused
        // branch or the snapshot match below) before the deadline
        // stamp reads it.
        let mut wait_s: u64;
        loop {
            // The loop sleeps on a channel wait with a timeout, never
            // a fixed sleep per tick: the main loop wakes it when the
            // peek ask changes or an explicit refresh parks, and the
            // timeout bounds every other re-evaluation to the debounce
            // slice. When the main loop drops the wake sender, the
            // worker exits with it.
            match fetch.wake.recv_timeout(korapy_tui::peek::DEBOUNCE) {
                Ok(()) => {}
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
            // The snapshot-clock anchor for this pass: stamping the
            // next snapshot deadline from here (not from after the
            // peek fetches below) keeps a slow peek from pushing the
            // snapshot poll back.
            let cycle_start = std::time::Instant::now();
            // A manual `r` refetch parks here: the main loop sets
            // the flag with the `FetchSnapshot` effect, and this
            // pass consumes it, so the next snapshot poll (or the
            // version re-check while refused) goes out at once
            // instead of waiting out the interval.
            let forced = fetch.refetch.swap(false, Ordering::SeqCst);
            if refused.load(Ordering::SeqCst) {
                wait_s = poll_s;
                snapshot_due = cycle_start + Duration::from_secs(wait_s);
                if !forced && !version_backoff_due(&mut version_backoff, std::time::Instant::now())
                {
                    continue;
                }
                let answer = client.version();
                let fingerprint = version_fingerprint(&answer);
                // The backoff counts the fetch from its completion, so
                // a slow version route cannot compress the cadence.
                note_version_seen(
                    &mut version_backoff,
                    std::time::Instant::now(),
                    &fingerprint,
                    poll_s,
                );
                let version = answer.ok();
                if tx.send(Event::Version { version }).is_err() {
                    return;
                }
                continue;
            }
            // T3: peek follows the mirrored ask: the main loop keeps
            // the slot in step after every event, like the ETag slot.
            // A failed peek fetch degrades only its own pane, so the
            // worker never touches the snapshot backoff for it.
            // An explicit `r` refresh waits here too: the main loop
            // only parks the target, and this thread performs the
            // fetch, so a silent server blocks the worker, never the
            // event loop and its ticker. The explicit fetch counts
            // toward the refresh cadence, so it never fires
            // back-to-back with the worker's own refresh.
            if let Some(target) = fetch.refresh.lock().unwrap().take() {
                let result = client.peek(&target.repo, target.number, target.role.as_deref(), None);
                // Re-check the ask after the fetch: a selection that
                // moved mid-fetch leaves the poll state alone, so the
                // pending arm for the new target survives instead of
                // re-entering the debounce. Only a still-current
                // target counts toward the refresh cadence, stamped
                // from its completion so a slow server still leaves an
                // idle gap before the next refresh.
                let current = fetch.slot.lock().unwrap().clone();
                if current.as_ref() == Some(&target) {
                    korapy_tui::peek::note_fetched(
                        &mut peek_poll,
                        target.clone(),
                        std::time::Instant::now(),
                    );
                }
                if tx.send(Event::PeekFetched { target, result }).is_err() {
                    return;
                }
            }
            // The Log tab's parked timeline target drains here, next
            // to the peek refresh: one fetch per park, folded back
            // through `TimelineFetched`. The pure core paces parks
            // (generation change, 10 s cadence), so the worker never
            // refetches on its own.
            if let Some(target) = fetch.timeline_refresh.lock().unwrap().take() {
                let result = client.timeline(&target.repo, target.number);
                if tx
                    .send(Event::TimelineFetched {
                        repo: target.repo,
                        number: target.number,
                        result,
                    })
                    .is_err()
                {
                    return;
                }
            }
            let ask = fetch.slot.lock().unwrap().clone();
            if let Some(target) =
                korapy_tui::peek::peek_due(&mut peek_poll, ask, std::time::Instant::now())
            {
                let result = client.peek(&target.repo, target.number, target.role.as_deref(), None);
                // `peek_due` stamped the decision; re-stamp the
                // completion so a slow server still leaves an idle gap
                // before the next refresh.
                korapy_tui::peek::note_fetched(
                    &mut peek_poll,
                    target.clone(),
                    std::time::Instant::now(),
                );
                if tx.send(Event::PeekFetched { target, result }).is_err() {
                    return;
                }
            }
            if !snapshot_poll_due(snapshot_due, std::time::Instant::now(), forced) {
                continue;
            }
            let etag = etag_slot.lock().unwrap().clone();
            // The worker hands the client result over untouched: the
            // pure transition folds it, so the worker and direct
            // polls share the one path.
            let answer = client.snapshot(etag.as_deref());
            match &answer {
                Ok(SnapshotFetch::Fresh { etag: next, .. }) => {
                    *etag_slot.lock().unwrap() = next.clone();
                    fails = 0;
                    wait_s = poll_s;
                }
                Ok(SnapshotFetch::NotModified) => {
                    fails = 0;
                    wait_s = poll_s;
                }
                Err(_) => {
                    // The capped doubling lives in the shared helper,
                    // so the header counts to this same wait instead
                    // of the bare interval.
                    fails = fails.saturating_add(1);
                    wait_s = constants::retry_interval_s(poll_s, fails);
                }
            }
            // Stamped from the pass anchor, not from after the peek
            // fetches above: a slow peek cannot push the snapshot poll
            // back, and an overrun pass simply fires again at once.
            snapshot_due = cycle_start + Duration::from_secs(wait_s);
            if tx.send(Event::Fetched(answer)).is_err() {
                return;
            }
        }
    })
}

/// Decode one terminal keypress to the key-table string the pure
/// core resolves (`j`, `gg`, `Ctrl-d`, `Enter`, ...). Anything the
/// version 1 table never names (Alt chords besides `Alt-Enter`,
/// function keys, `Left`) reads as no key, so the core never sees
/// it. `Ctrl-Enter` sends the open answer box and `Alt-Enter` breaks
/// its line (ticket 1554): both decode here, so the box below can
/// tell a send from a newline.
fn decode_key(key: crossterm::event::KeyEvent) -> Option<String> {
    use crossterm::event::{KeyCode, KeyModifiers};
    if key.modifiers.intersects(
        KeyModifiers::ALT | KeyModifiers::SUPER | KeyModifiers::HYPER | KeyModifiers::META,
    ) {
        // The one Alt chord the core names: the answer box newline.
        if key.code == KeyCode::Enter
            && key.modifiers.contains(KeyModifiers::ALT)
            && !key.modifiers.intersects(
                KeyModifiers::CONTROL
                    | KeyModifiers::SUPER
                    | KeyModifiers::HYPER
                    | KeyModifiers::META,
            )
        {
            return Some("Alt-Enter".to_string());
        }
        return None;
    }
    let ctrl = key.modifiers.contains(KeyModifiers::CONTROL);
    match key.code {
        KeyCode::Enter if ctrl => Some("Ctrl-Enter".to_string()),
        KeyCode::Enter if !ctrl => Some("Enter".to_string()),
        KeyCode::Esc if !ctrl => Some("Esc".to_string()),
        KeyCode::Tab if !ctrl => Some("Tab".to_string()),
        KeyCode::BackTab => Some("Shift-Tab".to_string()),
        KeyCode::Up if !ctrl => Some("Up".to_string()),
        KeyCode::Down if !ctrl => Some("Down".to_string()),
        KeyCode::PageUp => Some("PgUp".to_string()),
        KeyCode::PageDown => Some("PgDn".to_string()),
        KeyCode::Char('c' | 'C') if ctrl => Some("Ctrl-C".to_string()),
        KeyCode::Char('d' | 'D') if ctrl => Some("Ctrl-d".to_string()),
        KeyCode::Char('u' | 'U') if ctrl => Some("Ctrl-u".to_string()),
        KeyCode::Backspace if !ctrl => Some("Backspace".to_string()),
        KeyCode::Char(c) if !ctrl => Some(c.to_string()),
        _ => None,
    }
}

/// Decode bytes the OSC 11 reader stashed (a keypress typed while
/// the background query was in flight) into the key-table strings
/// the event loop folds. The byte twin of [`decode_key`]: single
/// printables and the control bytes map one to one, `ESC [` and
/// `ESC O` runs map to their key, and anything the version 1 table
/// never names (Alt chords, function keys, `Left`) reads as no key,
/// exactly like its twin. An unrecognised byte drops on its own, so
/// one strange byte never swallows the keys behind it.
fn stashed_keys(bytes: &[u8]) -> Vec<String> {
    fn control(byte: u8) -> Option<String> {
        match byte {
            0x0d => Some("Enter".to_string()),
            0x09 => Some("Tab".to_string()),
            0x7f => Some("Backspace".to_string()),
            0x03 => Some("Ctrl-C".to_string()),
            0x04 => Some("Ctrl-d".to_string()),
            0x15 => Some("Ctrl-u".to_string()),
            0x20..=0x7e => Some((byte as char).to_string()),
            _ => None,
        }
    }
    fn utf8_len(lead: u8) -> usize {
        if lead & 0x80 == 0 {
            1
        } else if lead & 0xe0 == 0xc0 {
            2
        } else if lead & 0xf0 == 0xe0 {
            3
        } else if lead & 0xf8 == 0xf0 {
            4
        } else {
            1
        }
    }
    let mut keys = Vec::new();
    let mut at = 0;
    while at < bytes.len() {
        if bytes[at] == 0x1b {
            let rest = &bytes[at + 1..];
            let run = rest
                .first()
                .is_some_and(|kind| *kind == b'[' || *kind == b'O');
            let mut end = 1;
            while run && end < rest.len() && end < 6 && !(0x40..=0x7e).contains(&rest[end]) {
                end += 1;
            }
            if run && end < rest.len() {
                match rest[end] {
                    b'A' => keys.push("Up".to_string()),
                    b'B' => keys.push("Down".to_string()),
                    b'Z' => keys.push("Shift-Tab".to_string()),
                    _ => {}
                }
                at += 1 + end + 1;
            } else {
                // A lone ESC, or a sequence cut short when the query
                // stopped: the ESC still reads, and the live tail (or
                // the next byte below) follows on its own.
                keys.push("Esc".to_string());
                at += 1;
            }
            continue;
        }
        let len = utf8_len(bytes[at]).min(bytes.len() - at);
        match std::str::from_utf8(&bytes[at..at + len]) {
            Ok(text) => {
                let mut chars = text.chars();
                match (chars.next(), chars.next()) {
                    (Some(one), None) if !one.is_control() => keys.push(one.to_string()),
                    (Some(one), None) => keys.extend(control(one as u8)),
                    _ => {}
                }
                at += len;
            }
            Err(_) => at += 1,
        }
    }
    keys
}

/// The input thread: keypresses into the one channel. Raw mode (held
/// by the terminal guard) turns `Ctrl-C` into a key event instead of
/// a signal, so the core's `QuitNow` arm always quits at once. A
/// bracketed paste lands as one `Paste` event (the guard enabled
/// mode 2004 on take), so the fold inserts it literally instead of
/// firing a key per line.
fn spawn_input(tx: Sender<Event>) -> thread::JoinHandle<()> {
    thread::spawn(move || loop {
        match crossterm::event::read() {
            Ok(crossterm::event::Event::Key(key)) => {
                if let Some(name) = decode_key(key) {
                    if tx.send(Event::Key { key: name }).is_err() {
                        return;
                    }
                }
            }
            Ok(crossterm::event::Event::Paste(text)) => {
                if tx.send(Event::Paste { text }).is_err() {
                    return;
                }
            }
            Ok(crossterm::event::Event::Resize(width, height)) => {
                if tx.send(Event::Resize { width, height }).is_err() {
                    return;
                }
            }
            Ok(_) => {}
            Err(_) => return,
        }
    })
}

/// Whether a finished copy still answers the latest `y`: the
/// loop issues one sequence id per copy and only the newest
/// answer folds, so a slow copy can never overwrite a fresh
/// flash. Pure, so the stale-answer test shares it with the loop.
fn copy_is_current(latest: u64, seq: u64) -> bool {
    seq == latest
}

/// Copy one URL on a worker thread and post the outcome back as
/// `CopyDone` through the one channel, like every other external
/// call. The tmux child waits up to `TMUX_WAIT_TIMEOUT` on a
/// wedged server before the seam kills it, so performing the copy
/// on the event loop would freeze keys, redraws and the flash for
/// that long; the thread owns the blocking wait and the loop stays
/// on keys, folding the answer when it arrives. A `y` while a
/// copy is still out only starts another thread: each posts its
/// own `CopyDone` with its sequence id, and the loop keeps the
/// newest one, dropping the stale rest.
/// Drop `RunAnswer` effects inside the pick window and clear the
/// in-flight send they just stored: an `Enter` that soon follows
/// the pick is the same reflex, not a send, and no worker will ever
/// answer a dropped send; without the clear every later `Enter`
/// would hit the in-flight guard with no `AnswerDone` ever folding,
/// permanently disabling sending. Pure over the two instants, so
/// tests pin it with fake clocks.
fn apply_send_debounce(
    app: &mut App,
    pending: Vec<Effect>,
    last_pick_at: Option<std::time::Instant>,
    now: std::time::Instant,
) -> Vec<Effect> {
    let mut dropped = false;
    let kept = pending
        .into_iter()
        .filter(|effect| {
            let drop_it = matches!(effect, Effect::RunAnswer { .. })
                && !korapy_tui::popup::send_allowed(last_pick_at, now);
            dropped |= drop_it;
            !drop_it
        })
        .collect();
    if dropped {
        app.answer_inflight = None;
    }
    kept
}

/// Whether the popup currently shows a confirm line: an `Enter`
/// now would send, so the loop stamps the pick for the debounce
/// window instead of running `korapy answer` twice on a reflex.
fn is_confirming(app: &App) -> bool {
    app.popup.as_ref().is_some_and(|pop| {
        matches!(
            pop.answer_mode,
            korapy_tui::popup::AnswerMode::Confirm { .. }
                | korapy_tui::popup::AnswerMode::ConfirmTyped { .. }
        )
    })
}

/// Run one answer send on a worker thread and post the outcome back
/// as `AnswerDone` through the one channel, like every other
/// external call. A missing `korapy` reports `NotFound` (the fold
/// shows the exact command to yank instead); anything else reports
/// its kind, and an exit reports its code with the capped streams.
fn spawn_answer(tx: Sender<Event>, seq: u64, argv: Vec<String>) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let result = match korapy_tui::answer_run::run_answer(&argv) {
            Ok(out) => app::AnswerRunResult::Ran {
                code: out.code,
                stdout: out.stdout,
                stderr: out.stderr,
            },
            Err(error) => app::AnswerRunResult::Failed(error.kind()),
        };
        let _ = tx.send(Event::AnswerDone { seq, result });
    })
}

/// Run one nudge on a worker thread and post whether it exited 0
/// back as `NudgeDone`. The answer stands however the nudge lands.
fn spawn_nudge(tx: Sender<Event>, seq: u64, argv: Vec<String>) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let ok = korapy_tui::answer_run::run_nudge(&argv)
            .map(|out| out.code == 0)
            .unwrap_or(false);
        let _ = tx.send(Event::NudgeDone { seq, ok });
    })
}

fn spawn_copy(tx: Sender<Event>, url: String, in_tmux: bool, seq: u64) -> thread::JoinHandle<()> {
    thread::spawn(move || {
        let outcome = korapy_tui::clipboard::copy_to_clipboard(
            &url,
            in_tmux,
            &korapy_tui::clipboard::run_tmux_load_buffer,
            &korapy_tui::clipboard::tmux_clipboard_setting,
            &korapy_tui::clipboard::write_terminal_bytes,
        );
        let _ = tx.send(Event::CopyDone { url, outcome, seq });
    })
}

/// The one snapshot poll behind `--plain`, sharing the interactive
/// path's wiring exactly: a snapshot carrying a schema different
/// from the last one seen re-reads `GET /v1/version` before anything
/// renders, so the two paths never disagree (design 2.4 step 1). A
/// mid-poll API-major change refuses the panes just like the
/// interactive sticky guard does.
fn run_plain_poll(client: &Client, app: &mut App) {
    for effect in poll_once(client, app, None) {
        if matches!(effect, Effect::FetchVersion) {
            let slot = Arc::new(Mutex::new(app.etag.clone()));
            let refused = Arc::new(AtomicBool::new(false));
            recheck_version(client, app, &slot, &refused);
            break;
        }
    }
}

/// Fetch the selected agent's peek once for `--plain peek`: the
/// plain path has no worker, so the one `/v1/peek` call for the
/// resolved target happens here, folded through the same answer
/// fold the worker uses, and a miss reads the pane's own miss
/// words instead of an empty print.
fn run_plain_peek(client: &Client, app: &mut App) {
    use korapy_tui::peek;
    let target = app.selected.as_deref().and_then(|id| {
        app.snapshot
            .as_ref()
            .and_then(|doc| peek::parse_selected(doc, id))
    });
    let Some(target) = target else {
        return;
    };
    let result = client.peek(&target.repo, target.number, target.role.as_deref(), None);
    let current = peek::resolve_target(app.snapshot.as_ref(), app.selected.as_deref(), &app.peek);
    peek::on_fetched(
        &mut app.peek,
        &target,
        result,
        current.as_ref(),
        app.home.view_width.max(1),
        app.ascii,
    );
}

/// The `--plain` print and exit code for a finished app state:
/// the refusal line on an API mismatch (exit 0, like the startup
/// refusal), the Home view (or the Agents table with `agents`) once
/// as plain lines with data (exit 0), the wrong-token sentence when
/// the snapshot poll said 401 (exit 3), else the down/never line
/// (exit 3). The wrong-token check sits before the empty-screen
/// fallthrough so a 401 never prints as down.
fn plain_result(app: &App, ascii: bool, view: PlainView) -> (String, i32) {
    if matches!(app.footer, Some(Footer::ApiMismatch { .. })) {
        return (footer_line(app), 0);
    }
    if app.snapshot.is_some() {
        let lines = match &view {
            PlainView::Home => render::plain_lines(app, ascii),
            PlainView::Agents => render::plain_agents_lines(app, ascii),
            // The Log ladder fetches its timeline in `run_plain_log`
            // (this path has no client): 0 with the fallback ladder,
            // 1 with the unknown-ticket line, like the live path.
            PlainView::Log(ref_) => match render::plain_log_lines(app, ascii, ref_, None, false) {
                Some(lines) => return (lines.join("\n"), 0),
                None => {
                    return (korapy_tui::popup::NO_LOG_YET.to_string(), 1);
                }
            },
            PlainView::Peek => render::plain_peek_lines(app, ascii),
            // The choices print through the same guard the popup
            // keys call: a saved copy, a dead server or a stale
            // read refuses with its sentence (exit 1), an unknown
            // or non-decision ref reads the miss line (exit 1).
            PlainView::Choices(ref_) => match render::plain_choices_lines(app, ascii, ref_) {
                Some(lines) => match app::refusal_for(app) {
                    Some((_, sentence)) => return (sentence, 1),
                    None => return (lines.join("\n"), 0),
                },
                None => {
                    return (format!("no decision {ref_} needs you"), 1);
                }
            },
        };
        return (lines.join("\n"), 0);
    }
    if matches!(app.footer, Some(Footer::WrongToken)) {
        return (words::WRONG_TOKEN.to_string(), 3);
    }
    // No snapshot: the cold outage footer names the tried address
    // when a poll failed; waiting (no poll answered yet) falls
    // back to the never line.
    if matches!(
        app.footer,
        Some(Footer::Down { .. }) | Some(Footer::Slow { .. }) | Some(Footer::BadSnapshot { .. })
    ) {
        return (footer_line(app), 3);
    }
    (words::down_line(words::NEVER), 3)
}

/// The `--verbose` stderr note for an unreadable answer: the same
/// reasoned footer sentence `--plain` prints, so a failure that
/// hides behind a saved copy still names its cause. `None` for
/// every other footer (an unreachable server already names itself
/// on stdout), so verbose stays quiet unless the answer needs it.
fn verbose_bad_answer_note(app: &App) -> Option<String> {
    match &app.footer {
        Some(Footer::BadSnapshot { .. }) => Some(format!("korapy-tui: {}", footer_line(app))),
        _ => None,
    }
}

/// Whether a keypress is already waiting on stdin: the OSC 11 query
/// never runs then, so it can never eat a keypress in flight.
fn poll_input_pending() -> bool {
    crossterm::event::poll(Duration::ZERO).unwrap_or(false)
}

/// Ask the terminal for its background (`OSC 11 ; ? ST`).
fn write_osc11_query() {
    use std::io::Write;
    let _ = write!(std::io::stdout(), "\x1b]11;?\x1b\\");
    let _ = std::io::stdout().flush();
}

/// One buffered OSC 11 read: the reply text when the terminal sent
/// a complete one, and the keypress bytes stashed for the event loop
/// when a keypress landed mid-query instead.
struct OscRead {
    reply: Option<String>,
    stashed: Vec<u8>,
}

/// Read the OSC 11 reply with the [`theme::query_timeout`] budget over
/// the injected input: one byte at a time, stopping at the completed
/// reply, at the timeout, or at the first byte that cannot continue one (a
/// mid-query keypress, decided by [`theme::osc11_continues`]). That
/// byte and its same-burst tail are stashed, never appended: the
/// query falls back to dark and the event loop still sees the
/// keypress. `read_byte` reports instead of waiting (`Ok(None)`
/// when nothing arrived yet, `Err` when the handle is dead), so the
/// budget is kept by the loop; `sleep_tick` yields between empty
/// reads and the tests inject a no-op for it.
fn read_osc11_reply_with(
    timeout: Duration,
    read_byte: &mut dyn FnMut() -> std::io::Result<Option<u8>>,
    sleep_tick: &dyn Fn(),
) -> OscRead {
    let deadline = std::time::Instant::now() + timeout;
    let mut out: Vec<u8> = Vec::new();
    let mut stashed: Vec<u8> = Vec::new();
    loop {
        if std::time::Instant::now() >= deadline {
            break;
        }
        match read_byte() {
            Err(_) => break,
            Ok(None) => {
                sleep_tick();
                continue;
            }
            Ok(Some(byte)) => {
                if !theme::osc11_continues(&out, byte) {
                    // A keypress, not a reply byte: a trailing ESC the read
                    // already holds opened it (a genuine reply holds an ESC
                    // only before its `\` close, which `byte` would have
                    // continued), so both ride to the event loop and no reply
                    // parses from the fragment.
                    if out.last() == Some(&0x1b) {
                        stashed.push(0x1b);
                        out.pop();
                    }
                    stashed.push(byte);
                    // The rest of the same keypress burst (an arrow's tail)
                    // is already waiting when the burst arrived together:
                    // only immediately-ready bytes join, capped, so a paste
                    // can never stall startup. Anything later stays in the
                    // tty buffer for the input thread.
                    while stashed.len() < 8 {
                        match read_byte() {
                            Ok(Some(tail)) => stashed.push(tail),
                            _ => break,
                        }
                    }
                    out.clear();
                    break;
                }
                out.push(byte);
                let text = String::from_utf8_lossy(&out);
                if text.contains('\x07') || text.contains("\x1b\\") {
                    break;
                }
                if out.len() > 64 {
                    break;
                }
            }
        }
    }
    let reply = if out.is_empty() {
        None
    } else {
        Some(String::from_utf8_lossy(&out).into_owned())
    };
    OscRead { reply, stashed }
}

/// `O_NONBLOCK | O_NOCTTY` on Linux: the query handle reports
/// instead of waiting, and opening it never acquires a controlling
/// terminal. Both values are stable Linux constants (`std` exposes
/// neither toggle). A unit test below pins the `O_NONBLOCK` bit
/// against the `O_APPEND` typo that once left the handle blocking
/// and hung every queried startup past its budget.
const QUERY_FLAGS: i32 = 0o4000 | 0o400;

/// Open the private tty handle for the OSC 11 read: fd 0's own
/// device first (which works with or without a controlling
/// terminal), falling back to `/dev/tty`.
fn open_query_tty() -> std::io::Result<std::fs::File> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut last = None;
    for path in ["/proc/self/fd/0", "/dev/tty"] {
        match std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(QUERY_FLAGS)
            .open(path)
        {
            Ok(opened) => return Ok(opened),
            Err(e) => last = Some(e),
        }
    }
    Err(last.expect("at least one path was tried"))
}

/// The production OSC 11 read: the bytes come off a private tty
/// handle opened non-blocking, never through fd 0 and never through
/// crossterm. `crossterm::event::poll` consumes what it sees into
/// its own reader buffer, so pairing it with a raw `read(fd 0)`
/// would strand the reply inside crossterm and block the raw read
/// forever; and fd 0 itself cannot go non-blocking without
/// disturbing the event loop that runs later. The private handle
/// carries its own flags, closes with the read, and leaves fd 0
/// exactly as found. A tty that cannot be opened at all skips the
/// read, like a raw mode that cannot be held: the query falls back
/// to dark.
fn read_osc11_reply(timeout: Duration) -> OscRead {
    let mut tty = match open_query_tty() {
        Ok(tty) => tty,
        Err(_) => {
            return OscRead {
                reply: None,
                stashed: Vec::new(),
            };
        }
    };
    read_osc11_reply_with(
        timeout,
        &mut || {
            use std::io::Read;
            let mut byte = [0u8; 1];
            match (&mut tty as &mut dyn Read).read(&mut byte) {
                Ok(1) => Ok(Some(byte[0])),
                Ok(_) => Err(std::io::Error::new(
                    std::io::ErrorKind::UnexpectedEof,
                    "the tty closed mid-query",
                )),
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => Ok(None),
                Err(e) => Err(e),
            }
        },
        &|| std::thread::sleep(Duration::from_millis(1)),
    )
}

/// Resolve the startup colour once: the pure decision over the
/// environment and the flags, then (only at truecolor or 256 with
/// the theme still undecided) the OSC 11 background query before
/// the event loop starts, then the final decision with the answer.
/// The query runs only when both standard streams are terminals, so
/// a pipe or a test run never waits on it. The query holds raw mode
/// around the write and the read: in cooked mode the tty echoes the
/// terminal's reply onto the main screen (caret notation on a pty)
/// and canonical mode withholds reply bytes until a newline, so the
/// read would time out and the leftover bytes would land in the
/// event loop as keypresses (a `:` opening the command line). The
/// guard drops on every path below, leaving the terminal exactly as
/// found; a terminal that cannot enter raw mode skips the query and
/// falls back to dark instead of risking a cooked read. Returns the
/// decision, the stored `:theme auto` answer beside it, and any
/// keypress bytes the query stashed (the interactive loop replays
/// them first, so a stashed key typed mid-query is never eaten; a
/// byte that continued the reply prefix still read as reply text
/// (see [`theme::osc11_continues`]); `--plain`
/// drops them with the loop it never runs).
fn startup_color(color_flag: &str, theme_flag: &str) -> (theme::ColorChoice, Theme, Vec<u8>) {
    let env = theme::ColorEnv::from_std();
    let first = theme::decide_color(&env, color_flag, theme_flag, theme::OscAnswer::Unknown);
    let stashed = std::cell::RefCell::new(Vec::new());
    let answer = if first.query_background
        && std::io::stdin().is_terminal()
        && std::io::stdout().is_terminal()
    {
        match terminal::RawModeGuard::take() {
            Ok(_raw) => {
                theme::query_background_color(&poll_input_pending, &write_osc11_query, &|wait| {
                    let read = read_osc11_reply(wait);
                    stashed.borrow_mut().extend(read.stashed);
                    read.reply
                })
            }
            Err(_) => theme::OscAnswer::Unknown,
        }
    } else {
        theme::OscAnswer::Unknown
    };
    let choice = theme::decide_color(&env, color_flag, theme_flag, answer);
    let auto_theme = theme::decide_color(&env, color_flag, "auto", answer).theme;
    (choice, auto_theme, stashed.into_inner())
}
fn run_plain(
    client: &Client,
    ascii: bool,
    choice: &theme::ColorChoice,
    auto_theme: Theme,
    poll_s: u64,
    view: PlainView,
    saver: &mut Saver,
) -> i32 {
    // The startup triple resolves once here: the flag, the theme
    // and the colour depth all land in `App`, and the draw paths
    // read the stored facts instead of the environment. The poll
    // interval rides along too for the cold down header.
    let mut app = App {
        footer: Some(Footer::Waiting {
            addr: client.addr().to_string(),
        }),
        server_addr: client.addr().to_string(),
        poll_s,
        ascii,
        auto_ascii: theme::auto_ascii(),
        auto_theme,
        palette: theme::Palette::resolve(choice.theme, choice.depth),
        home: korapy_tui::home::HomeState {
            help_color: theme::color_summary(choice),
            ..Default::default()
        },
        ..Default::default()
    };
    match startup_version(client, &mut app) {
        Startup::Refused(line) => {
            println!("{line}");
            return 0;
        }
        Startup::WrongToken => {
            println!("{}", words::WRONG_TOKEN);
            return 3;
        }
        // The version route never answered, or answered
        // unreadably: the snapshot poll still runs below and its
        // result drives the line, so a version-only failure never
        // reads as a dead server while `/v1/snapshot` is healthy.
        // A server that stays down fails the poll too, and the
        // cold down footer names the same tried address.
        Startup::Down | Startup::Go => {}
    }
    // The startup warning survives this poll at the same schema
    // (`note_fetch` keeps it); a schema that moved between the two
    // reads re-checks the version route now, like the loop does.
    run_plain_poll(client, &mut app);
    if view == PlainView::Peek {
        run_plain_peek(client, &mut app);
    }
    // A good plain poll refreshes the saved copy for the next
    // interactive start; `--plain` never reads it.
    saver.maybe_write(client.addr(), &app);
    // `--verbose` names the unreadable answer on stderr beside the
    // stdout line, so a saved copy hiding the failure still leaves
    // the reason in the log.
    if saver.verbose {
        if let Some(note) = verbose_bad_answer_note(&app) {
            eprintln!("{note}");
        }
    }
    if let PlainView::Log(ref_) = &view {
        return run_plain_log(client, &app, ascii, ref_);
    }
    let (line, code) = plain_result(&app, ascii, view);
    println!("{line}");
    code
}

/// `--plain log <ref>`: one ticket's ladder once as plain lines,
/// with the timeline folded in while it answers. Step-1 snapshot
/// data with the older-data note when the timeline fetch fails;
/// `no log yet` with exit 1 when the snapshot names no such ticket,
/// exit 3 when the server is unreachable, exit 4 on a bad ref.
fn run_plain_log(client: &Client, app: &App, ascii: bool, ref_: &str) -> i32 {
    let ascii = theme::resolve_ascii(ascii, app.ascii, app.auto_ascii);
    if matches!(app.footer, Some(Footer::ApiMismatch { .. })) {
        println!("{}", footer_line(app));
        return 0;
    }
    if app.snapshot.is_none() {
        let (line, code) = plain_result(app, ascii, PlainView::Home);
        println!("{line}");
        return code;
    }
    let (repo, number) = match korapy_tui::logtab::parse_ref(ref_) {
        Some(pair) => pair,
        None => {
            eprintln!("korapy-tui: log wants repo#number, got {ref_:?}");
            return 4;
        }
    };
    // One blocking fetch: `--plain` prints once and exits, so no
    // worker paces this. A miss or a failure falls back to step 1
    // with the older-data note, never to invented steps. Bold reads
    // only on a colour terminal: a pipe carries no escapes.
    let timeline = client.timeline(&repo, number).ok().flatten();
    let bold = std::io::stdout().is_terminal() && app.coloured();
    match render::plain_log_lines(app, ascii, ref_, timeline.as_ref(), bold) {
        Some(lines) => {
            println!("{}", lines.join("\n"));
            0
        }
        None => {
            println!("{}", korapy_tui::popup::NO_LOG_YET);
            1
        }
    }
}

fn main() {
    let argv: Vec<String> = std::env::args().collect();
    let config = match parse_args(&argv) {
        Ok(config) => config,
        Err(message) => {
            eprintln!("korapy-tui: {message}");
            std::process::exit(4);
        }
    };
    if config.help {
        print!("{}", help_text());
        return;
    }
    if config.version {
        println!("{}", constants::version_string());
        return;
    }
    let client = match Client::loopback(&config.addr) {
        Ok(client) => client.with_timeouts(
            Duration::from_secs(config.connect_timeout_s),
            Duration::from_secs(config.read_timeout_s),
        ),
        Err(message) => {
            eprintln!("korapy-tui: {message}");
            std::process::exit(4);
        }
    };
    // The colour decision resolves once here (the flags, then the
    // environment, then the OSC 11 background query only at
    // truecolor or 256 with the theme still undecided), and the
    // ASCII fallback with it. Nothing is persisted: every launch
    // re-reads the flags and the environment, then the stored `App`
    // facts carry the session. The panic hook and the signal watcher
    // install before the colour query, not after it: the query holds
    // raw mode for the query budget (100 ms by default, see
    // `theme::query_timeout`), and a panic or a signal inside that
    // window must still restore the terminal instead of leaving raw
    // mode on.
    terminal::install_panic_hook();
    // SIGTERM, SIGHUP and SIGINT kill without running `Drop`, so the
    // watcher restores the terminal first and the process exits with
    // 128 plus the signal number. A failed watch leaves that exact
    // reported bug in place, so it exits like a failed take below.
    let _signal_restore = match terminal::spawn_signal_restore() {
        Ok(handle) => handle,
        Err(e) => {
            eprintln!("korapy-tui: cannot watch for signals: {e}");
            std::process::exit(3);
        }
    };
    let (choice, auto_theme, stash) = startup_color(&config.color, &config.theme);
    let auto_ascii = theme::auto_ascii();
    let plain = config.plain || !std::io::stdout().is_terminal();
    if plain {
        let mut saver = Saver::new(&config);
        std::process::exit(run_plain(
            &client,
            config.ascii,
            &choice,
            auto_theme,
            config.poll_s,
            config.plain_view,
            &mut saver,
        ));
    }

    let _guard = match TerminalGuard::take() {
        Ok(guard) => guard,
        Err(e) => {
            eprintln!("korapy-tui: cannot take the terminal: {e}");
            // The design closes the exit codes at 0, 3 and 4: a
            // terminal that cannot be taken is an environment
            // failure, not a usage error, so it reads as 3.
            std::process::exit(3);
        }
    };

    // The terminal the loop draws: created before any network, so
    // a saved copy renders at once even while the server is still
    // building its first answer.
    let mut terminal =
        match ratatui::Terminal::new(ratatui::backend::CrosstermBackend::new(std::io::stdout())) {
            Ok(terminal) => terminal,
            Err(e) => {
                eprintln!("korapy-tui: cannot take the terminal: {e}");
                std::process::exit(3);
            }
        };
    let mut app = App {
        footer: Some(Footer::Waiting {
            addr: client.addr().to_string(),
        }),
        server_addr: client.addr().to_string(),
        poll_s: config.poll_s,
        ascii: config.ascii,
        auto_ascii,
        auto_theme,
        palette: theme::Palette::resolve(choice.theme, choice.depth),
        home: korapy_tui::home::HomeState {
            help_color: theme::color_summary(&choice),
            ..Default::default()
        },
        ..Default::default()
    };
    // A bare `agents` positional opens the table instead of Home; the
    // first snapshot poll reclamps the selection to its sort order.
    if config.plain_view == PlainView::Agents {
        app.screen = korapy_tui::app::Screen::Agents;
    }
    // Seed the half-screen height from the real terminal size: the
    // renderer learns the same size each frame, and the state
    // mirrors it here so motions match the screen from the start.
    if let Ok((width, height)) = crossterm::terminal::size() {
        let _ = app::update(&mut app, Event::Resize { width, height });
    }
    let mut saver = Saver::new(&config);
    // Before the first request, a valid saved copy for this address
    // renders at once with its age, so the start feels instant
    // whatever the server does. The copy is the first full paint,
    // so its words land contiguously; with no copy the first paint
    // stays the first answer, exactly like a start with no copy on
    // disk. Either way the loop below owns every later draw, so
    // keys, resize and redraw all work while the first request is
    // still pending.
    if let Some((snapshot, built_at)) = saver.load(client.addr(), unix_now()) {
        let now = unix_now();
        app.apply_saved(snapshot, built_at, now);
        let _ = render::draw_home(&mut terminal, &app, config.ascii);
    }
    // The one ETag owner both poll paths share: the worker re-reads
    // it before every poll, and the main loop mirrors `App.etag`
    // into it after every event (see below).
    let etag_slot: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
    // The one refusal owner the worker reads: while an API-major
    // refusal holds, the worker polls the version route only. The
    // startup probe sets it through the first version event, so the
    // worker starts in snapshot mode and switches to version-only
    // only once the refusal folds, exactly like a mid-run refusal.
    let refused = Arc::new(AtomicBool::new(false));
    // T3: the one peek owner the worker reads. The main loop mirrors
    // the resolved ask into it after every event (see below); the
    // worker fetches only while it names a target, so an empty fleet
    // or a refused server costs zero peek calls.
    let peek_slot: Arc<Mutex<Option<korapy_tui::peek::PeekTarget>>> =
        Arc::new(Mutex::new(korapy_tui::peek::ask_for(&app)));
    // T3: the explicit-refresh parking slot the worker drains. The
    // main loop only parks the `r` target here and never fetches
    // itself, so a silent server blocks the worker thread, never
    // the event loop and its ticker.
    let peek_refresh: Arc<Mutex<Option<korapy_tui::peek::PeekTarget>>> = Arc::new(Mutex::new(None));
    // The Log tab's timeline parking slot the worker drains. The
    // main loop only parks the target here and never fetches
    // itself, so a silent server blocks the worker thread, never
    // the event loop and its ticker.
    let timeline_refresh: Arc<Mutex<Option<korapy_tui::logtab::TimelineTarget>>> =
        Arc::new(Mutex::new(None));
    let (tx, rx): (Sender<Event>, Receiver<Event>) = mpsc::channel();
    // A keypress the OSC 11 reader refused as reply text never waits
    // in the tty: the reader stashed its bytes instead of eating them,
    // so they enter the event loop ahead of every live keypress.
    for key in stashed_keys(&stash) {
        if tx.send(Event::Key { key }).is_err() {
            break;
        }
    }
    // T3: the worker's wake channel. The main loop pings it when the
    // peek ask changes or an explicit refresh parks, so the worker
    // re-evaluates at once; otherwise it sleeps on the receive with a
    // debounce timeout (never a fixed sleep per tick).
    let (wake_tx, wake_rx): (Sender<()>, Receiver<()>) = mpsc::channel();
    // The manual-refetch flag the worker consumes: `r` emits
    // `Effect::FetchSnapshot`, and the loop below parks it here so
    // the next worker pass polls at once instead of waiting out
    // the interval. The worker owns the poll timer; the flag only
    // makes one pass due.
    let snapshot_refetch = Arc::new(AtomicBool::new(false));
    let _ticker = spawn_ticker(tx.clone());
    let _fetcher = spawn_fetcher(
        tx.clone(),
        client.clone(),
        config.poll_s,
        Arc::clone(&etag_slot),
        Arc::clone(&refused),
        FetchInputs {
            slot: Arc::clone(&peek_slot),
            refresh: Arc::clone(&peek_refresh),
            wake: wake_rx,
            refetch: Arc::clone(&snapshot_refetch),
            timeline_refresh: Arc::clone(&timeline_refresh),
        },
    );
    let _input = spawn_input(tx.clone());
    // The startup probe goes out now that the loop owns the screen:
    // its version and snapshot answers arrive as events, so the
    // first request never holds keys, resize or redraw.
    let _startup = spawn_startup(tx.clone(), client.clone());
    // Whether the copy route starts at tmux: resolved once at
    // startup from the environment, like the theme and the ASCII
    // fallback, so the loop never re-reads it per copy. An empty
    // TMUX reads as unset, so a leaked empty variable never sends
    // a copy down the tmux route.
    let in_tmux = std::env::var("TMUX").is_ok_and(|v| !v.is_empty());
    // The sequence id the latest `y` was issued with: every copy
    // carries its own id back, and an answer for an older `y` is
    // dropped before the fold, so a slow copy can never overwrite
    // a fresh flash. No `CopyDone` carries 0: the first `y` issues
    // 1, so nothing is current before the first copy.
    let mut copy_seq: u64 = 0;
    // When the popup last entered its confirm line: an `Enter` that
    // would send inside the pick window is the same reflex as the
    // pick, not a second decision, so the loop drops it before the
    // fold instead of running `korapy answer` twice.
    let mut answer_pick_at: Option<std::time::Instant> = None;
    // The draft environment, read once at startup like the theme:
    // every draft read and write resolves through it.
    let draft_env = korapy_tui::drafts::Env::live();
    // Quits break out of the loop so `TerminalGuard` drops (restoring
    // the terminal) before the process exits with the quit code.
    let mut quit_code: Option<i32> = None;
    'events: for event in rx {
        if let Event::CopyDone { seq, .. } = &event {
            if !copy_is_current(copy_seq, *seq) {
                continue;
            }
        }
        // Only an event that carried a good snapshot may refresh
        // the copy: a failed poll keeps the old snapshot on screen,
        // and writing then would re-date it as fresh (see
        // `carried_good_snapshot`). The event moves into the step,
        // so the check runs first. `r` refetches at once through the
        // worker and replaces the copy on the good answer.
        let good = carried_good_snapshot(&event);
        let was_confirming = is_confirming(&app);
        let pending = render::step(&mut app, event, &mut terminal, config.ascii);
        // Entering the confirm line stamps the pick: an `Enter`
        // inside the pick window is the same reflex, not a send.
        if is_confirming(&app) && !was_confirming {
            answer_pick_at = Some(std::time::Instant::now());
        }
        let now = std::time::Instant::now();
        let pending = apply_send_debounce(&mut app, pending, answer_pick_at, now);
        if good {
            saver.maybe_write(client.addr(), &app);
        }
        // Mirror the authoritative tag into the worker's slot, so a
        // manual refetch is visible to the next worker poll, the
        // sticky refusal into the worker's mode flag, and the
        // resolved peek target into the worker's ask slot.
        *etag_slot.lock().unwrap() = app.etag.clone();
        refused.store(is_refused(&app), Ordering::SeqCst);
        // Wake the worker only when its ask actually changed: the
        // debounce still gates the fetch, so rapid motion costs one
        // call after it rests while an unchanged selection costs
        // nothing extra.
        let ask = korapy_tui::peek::ask_for(&app);
        {
            let mut slot = peek_slot.lock().unwrap();
            if *slot != ask {
                *slot = ask;
                let _ = wake_tx.send(());
            }
        }
        let mut i = 0;
        while i < pending.len() {
            match &pending[i] {
                Effect::FetchSnapshot => {
                    // A manual refetch parks the flag and wakes the
                    // fetch worker: the worker consumes the flag and
                    // polls at once with the mirrored tag, so no HTTP
                    // ever runs on the UI thread. The answered poll
                    // folds through `note_fetch`, whose ok footer
                    // refreshes the header's data-as-of line; the
                    // selection, the peek and the focus never move.
                    snapshot_refetch.store(true, Ordering::SeqCst);
                    let _ = wake_tx.send(());
                }
                Effect::FetchVersion => {
                    // A snapshot carried a new schema: re-read the
                    // version route now and fold the answer through
                    // the pure transition, like a worker answer.
                    if let Some(code) = recheck_version(&client, &mut app, &etag_slot, &refused) {
                        quit_code = Some(code);
                        break 'events;
                    }
                }
                Effect::Quit(code) => {
                    quit_code = Some(*code);
                    break 'events;
                }
                // T3: an explicit refresh parks its target for the
                // worker; the fetch happens off the event loop and
                // the answer folds back through the existing
                // `PeekFetched` path, so a silent server never
                // freezes the input and ticker. The worker owns the
                // follow cadence otherwise.
                Effect::FetchPeek {
                    id,
                    repo,
                    number,
                    role,
                } => {
                    *peek_refresh.lock().unwrap() = Some(korapy_tui::peek::PeekTarget {
                        id: id.clone(),
                        repo: repo.clone(),
                        number: *number,
                        role: role.clone(),
                    });
                    // Wake the worker so the parked refresh is picked
                    // up at once instead of waiting out the slice.
                    let _ = wake_tx.send(());
                }
                // The Log tab's timeline fetch parks its target for
                // the worker, like the peek refresh: the fetch
                // happens off the event loop and the answer folds
                // back through `TimelineFetched`, so a silent server
                // never freezes the input and ticker.
                Effect::FetchTimeline { repo, number } => {
                    *timeline_refresh.lock().unwrap() = Some(korapy_tui::logtab::TimelineTarget {
                        repo: repo.clone(),
                        number: *number,
                    });
                    let _ = wake_tx.send(());
                }
                // `y` copies the shown URL through the one
                // clipboard path on a worker thread: inside tmux
                // `tmux load-buffer -w -` owns the write, else an
                // OSC 52 sequence goes to the terminal. The tmux
                // child can wait out its deadline on a wedged
                // server, so running it here would freeze keys,
                // redraws and the flash; the thread posts the
                // outcome back as `CopyDone` through the same
                // channel, like every other external call, and the
                // pure core folds it into the prompt-row flash.
                Effect::Yank(url) => {
                    copy_seq += 1;
                    spawn_copy(tx.clone(), url.clone(), in_tmux, copy_seq);
                }
                // The answer run goes out on a worker thread, like a
                // copy: the tracker read can outlive the UI, so the
                // thread owns the bounded wait and the loop stays on
                // keys, folding the outcome when it arrives.
                Effect::RunAnswer { seq, argv } => {
                    spawn_answer(tx.clone(), *seq, argv.clone());
                }
                // The nudge runs the same way: best effort, and the
                // answer stands however it lands.
                Effect::RunNudge { seq, argv } => {
                    spawn_nudge(tx.clone(), *seq, argv.clone());
                }
                // Drafts read and write synchronously on the loop:
                // tiny local files, so no thread, and in-order by
                // construction (a later keystroke never lands ahead
                // of an earlier one).
                Effect::DraftLoad { reference, kind } => {
                    let text = korapy_tui::drafts::load(reference, *kind, &draft_env);
                    let _ = tx.send(Event::DraftLoaded {
                        reference: reference.clone(),
                        kind: *kind,
                        text,
                    });
                }
                Effect::DraftSave {
                    reference,
                    kind,
                    text,
                } => {
                    let saved =
                        korapy_tui::drafts::save(reference, *kind, &draft_env, text).is_ok();
                    let _ = tx.send(Event::DraftSaved {
                        reference: reference.clone(),
                        kind: *kind,
                        saved,
                    });
                }
                Effect::DraftDelete { reference, kind } => {
                    korapy_tui::drafts::delete(reference, *kind, &draft_env);
                }
            }
            i += 1;
        }
        // Follow-up effects land synchronously above (a version
        // re-check rewrites the footer), so the frame redraws with
        // them before the next event.
        let _ = render::draw_home(&mut terminal, &app, config.ascii);
    }
    drop(_guard);
    if let Some(code) = quit_code {
        std::process::exit(code);
    }
}

/// Whether an API-major refusal currently holds: the worker's
/// version-only mode follows this, mirrored from the sticky footer.
fn is_refused(app: &App) -> bool {
    matches!(app.footer, Some(Footer::ApiMismatch { .. }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::thread;

    fn key(code: KeyCode, modifiers: KeyModifiers) -> KeyEvent {
        KeyEvent::new(code, modifiers)
    }

    #[test]
    fn every_version_1_key_decodes_and_nothing_else_reaches_the_core() {
        use KeyCode::*;
        let plain = KeyModifiers::NONE;
        for (code, modifiers, want) in [
            (Char('j'), plain, "j"),
            (Char('k'), plain, "k"),
            (Char('q'), plain, "q"),
            (Char('G'), plain, "G"),
            (Char('?'), plain, "?"),
            (Char('/'), plain, "/"),
            (Char(':'), plain, ":"),
            (Char('5'), plain, "5"),
            (Enter, plain, "Enter"),
            (Esc, plain, "Esc"),
            (Backspace, plain, "Backspace"),
            (Tab, plain, "Tab"),
            (Up, plain, "Up"),
            (Down, plain, "Down"),
            (PageUp, plain, "PgUp"),
            (PageDown, plain, "PgDn"),
        ] {
            assert_eq!(decode_key(key(code, modifiers)).as_deref(), Some(want));
        }
        assert_eq!(
            decode_key(key(KeyCode::BackTab, plain)).as_deref(),
            Some("Shift-Tab")
        );
        let ctrl = KeyModifiers::CONTROL;
        assert_eq!(
            decode_key(key(KeyCode::Char('c'), ctrl)).as_deref(),
            Some("Ctrl-C")
        );
        assert_eq!(
            decode_key(key(KeyCode::Char('d'), ctrl)).as_deref(),
            Some("Ctrl-d")
        );
        assert_eq!(
            decode_key(key(KeyCode::Char('u'), ctrl)).as_deref(),
            Some("Ctrl-u")
        );
        // Kept out of version 1: Alt chords (besides the answer box
        // newline), function keys and the arrow the table never
        // names never reach the core.
        assert_eq!(decode_key(key(Char('j'), KeyModifiers::ALT)), None);
        assert_eq!(decode_key(key(KeyCode::F(1), plain)), None);
        assert_eq!(decode_key(key(KeyCode::Left, plain)), None);
        // The answer box verbs: `Ctrl-Enter` sends, `Alt-Enter`
        // breaks the line.
        assert_eq!(decode_key(key(Enter, ctrl)).as_deref(), Some("Ctrl-Enter"));
        assert_eq!(
            decode_key(key(Enter, KeyModifiers::ALT)).as_deref(),
            Some("Alt-Enter")
        );
        assert_eq!(
            decode_key(key(Enter, KeyModifiers::ALT | KeyModifiers::CONTROL)),
            None
        );
    }

    #[test]
    fn both_confirm_lines_stamp_the_send_debounce() {
        // The debounce stamps the pick on entering either confirm
        // line, so a reflex `Enter` inside the window drops on both
        // sends: the option pick and the typed text alike.
        use korapy_tui::popup::{AnswerMode, Popup};
        let confirming = |mode| {
            let mut app = App::default();
            app.popup = Some(Popup {
                answer_mode: mode,
                ..Default::default()
            });
            is_confirming(&app)
        };
        assert!(confirming(AnswerMode::Confirm {
            number: 1,
            note: None
        }));
        assert!(confirming(AnswerMode::ConfirmTyped { discuss: false }));
        assert!(confirming(AnswerMode::ConfirmTyped { discuss: true }));
        assert!(!confirming(AnswerMode::Pick));
        assert!(!confirming(AnswerMode::Edit {
            target: korapy_tui::popup::EditTarget::Own,
        }));
        assert!(!confirming(AnswerMode::ConfirmRisky {
            labels: vec!["security".to_string()],
            option: Some(1),
            message: None,
            discuss: false,
        }));
    }

    #[test]
    fn a_reflex_enter_drops_the_send_without_wedging_later_ones() {
        // A `RunAnswer` inside the pick window is the same reflex
        // as the pick: the loop drops it *and* clears the in-flight
        // send it just stored, since no worker will ever answer it.
        // Without the clear every later `Enter` would hit the
        // in-flight guard with no `AnswerDone` ever folding.
        use korapy_tui::app::AnswerInflight;
        let pending = || {
            vec![Effect::RunAnswer {
                seq: 0,
                argv: vec!["answer".to_string(), "repo-a#38".to_string()],
            }]
        };
        let inflight = || AnswerInflight {
            seq: 0,
            reference: "repo-a#38".to_string(),
            option: Some(1),
            message: None,
            discuss: false,
            has_agent: false,
            ops_root: None,
        };
        let now = std::time::Instant::now();
        let mut app = App {
            answer_inflight: Some(inflight()),
            ..Default::default()
        };
        let kept = apply_send_debounce(
            &mut app,
            pending(),
            Some(now - std::time::Duration::from_millis(100)),
            now,
        );
        assert!(kept.is_empty(), "the reflex send drops");
        assert!(
            app.answer_inflight.is_none(),
            "the dropped send clears, so the next Enter sends"
        );
        app.answer_inflight = Some(inflight());
        let kept = apply_send_debounce(
            &mut app,
            pending(),
            Some(now - std::time::Duration::from_secs(2)),
            now,
        );
        assert_eq!(kept.len(), 1, "a deliberate send runs");
        assert!(app.answer_inflight.is_some());
    }

    #[test]
    fn stashed_bytes_decode_like_live_keys() {
        // The byte twin of the key table above: printables and the
        // control bytes map one to one, `ESC [` runs map to their
        // key, and anything the table never names reads as no key.
        for (bytes, want) in [
            (b"q".as_slice(), vec!["q"]),
            (b"j".as_slice(), vec!["j"]),
            (b"\x1b".as_slice(), vec!["Esc"]),
            (b"\r".as_slice(), vec!["Enter"]),
            (b"\t".as_slice(), vec!["Tab"]),
            (b"\x7f".as_slice(), vec!["Backspace"]),
            (b"\x03".as_slice(), vec!["Ctrl-C"]),
            (b"\x04".as_slice(), vec!["Ctrl-d"]),
            (b"\x15".as_slice(), vec!["Ctrl-u"]),
            (b"\x1b[A".as_slice(), vec!["Up"]),
            (b"\x1b[B".as_slice(), vec!["Down"]),
            (b"\x1b[Z".as_slice(), vec!["Shift-Tab"]),
            (b"\x1b[D".as_slice(), vec![]),
            (b"q\x1b[A".as_slice(), vec!["q", "Up"]),
        ] {
            assert_eq!(stashed_keys(bytes), want, "stashed {bytes:?} decodes");
        }
    }

    /// Script the reader's seams: `steps` answers each non-blocking
    /// read in order (`Ok` a byte, `Ok(None)` nothing yet, `Err` a
    /// dead handle), and the sleep between empty reads is a no-op.
    /// The timeout never fires (a long budget, scripted answers), so
    /// the script fully decides.
    fn scripted_read(steps: Vec<std::io::Result<Option<u8>>>) -> OscRead {
        use std::cell::RefCell;
        let steps = RefCell::new(steps);
        read_osc11_reply_with(
            Duration::from_secs(60),
            &mut || {
                let mut held = steps.borrow_mut();
                if held.is_empty() {
                    Err(std::io::Error::new(
                        std::io::ErrorKind::BrokenPipe,
                        "the script ran out",
                    ))
                } else {
                    held.remove(0)
                }
            },
            &|| {},
        )
    }

    /// Script one reply burst: each byte arrives at once, then the
    /// handle dies (a closed reply reads whole, nothing more).
    fn burst_read(bytes: &[u8]) -> OscRead {
        let steps: Vec<std::io::Result<Option<u8>>> =
            bytes.iter().map(|byte| Ok(Some(*byte))).collect();
        scripted_read(steps)
    }

    #[test]
    fn a_clean_reply_reads_whole_with_nothing_stashed() {
        // A genuine burst (`ESC ] 1 1 ; rgb:...` closed by BEL)
        // parses whole and stashes nothing.
        let burst = b"\x1b]11;rgb:ffff/ffff/ffff\x07".to_vec();
        let read = burst_read(&burst);
        assert_eq!(read.reply, Some(String::from_utf8(burst).unwrap()));
        assert!(read.stashed.is_empty(), "a clean reply stashes nothing");
        // The `ESC \` close reads the same way.
        let burst = b"\x1b]11;rgb:0000/0000/0000\x1b\\".to_vec();
        let read = burst_read(&burst);
        assert_eq!(read.reply, Some(String::from_utf8(burst).unwrap()));
        assert!(read.stashed.is_empty(), "a clean reply stashes nothing");
    }

    #[test]
    fn a_mid_query_keypress_is_stashed_not_eaten() {
        // The review's failing case: `q` within the query window, no
        // reply bytes at all. Nothing parses; the byte rides along.
        let read = scripted_read(vec![Ok(Some(b'q')), Err(io_error())]);
        assert_eq!(read.reply, None);
        assert_eq!(read.stashed, vec![b'q']);
        assert_eq!(stashed_keys(&read.stashed), vec!["q"]);
        // An arrow landing on an idle line: the burst reads whole
        // through the drain, and decodes to its key.
        let read = scripted_read(vec![
            Ok(Some(0x1b)),
            Ok(Some(b'[')),
            Ok(Some(b'A')),
            Err(io_error()),
        ]);
        assert_eq!(read.reply, None);
        assert_eq!(read.stashed, vec![0x1b, b'[', b'A']);
        assert_eq!(stashed_keys(&read.stashed), vec!["Up"]);
        // A keypress corrupting a partial reply: the reply fragment
        // drops (no parse from it) and the keypress still rides.
        let mut steps: Vec<std::io::Result<Option<u8>>> = b"\x1b]11;rgb:ff"
            .iter()
            .map(|byte| Ok(Some(*byte)))
            .collect();
        steps.push(Ok(Some(b'q')));
        steps.push(Err(io_error()));
        let read = scripted_read(steps);
        assert_eq!(read.reply, None);
        assert_eq!(read.stashed, vec![b'q']);
        // A silent terminal: empty reads, then the handle dies;
        // nothing parses and nothing stashes.
        let read = scripted_read(vec![Ok(None), Ok(None), Err(io_error())]);
        assert_eq!(read.reply, None);
        assert!(read.stashed.is_empty());
    }

    #[test]
    fn a_continuing_mid_query_byte_reads_as_reply_text() {
        // Ticket 1707 (a review low from #1552): a keypress byte that
        // continues a genuine in-flight prefix (a hex digit here, like
        // the `f` in `rgb:ff`) reads as reply text and is eaten, while
        // a letter outside the colour lead still stashes. The `q` case
        // above pins the stash; this pins the consciously kept
        // residual, so the absolute wording stays narrowed.
        let mut steps: Vec<std::io::Result<Option<u8>>> = b"\x1b]11;rgb:ff"
            .iter()
            .map(|byte| Ok(Some(*byte)))
            .collect();
        steps.push(Ok(Some(b'f')));
        steps.push(Err(io_error()));
        let read = scripted_read(steps);
        assert_eq!(
            read.reply,
            Some("\x1b]11;rgb:fff".to_string()),
            "a continuing byte joins the fragment instead of stashing"
        );
        assert!(read.stashed.is_empty(), "the eaten byte stashes nothing");
    }

    /// The dead handle behind an exhausted script: the test analogue
    /// of a tty that closed mid-query.
    fn io_error() -> std::io::Error {
        std::io::Error::new(std::io::ErrorKind::BrokenPipe, "the script ran out")
    }

    #[test]
    fn the_query_handle_is_non_blocking() {
        // `QUERY_FLAGS` once named `O_APPEND` (`0o2000`) instead of
        // `O_NONBLOCK` (`0o4000`): the read loop's first empty read
        // then blocked forever, hanging every queried startup. The
        // kernel reports the live flags through fdinfo, so this pins
        // the bit itself instead of the spelling.
        let tty = open_query_tty().expect("a query handle opens in the test too");
        use std::os::unix::io::AsRawFd;
        let info = std::fs::read_to_string(format!("/proc/self/fdinfo/{}", tty.as_raw_fd()))
            .expect("fdinfo reads on Linux");
        let flags = info
            .lines()
            .find_map(|line| line.strip_prefix("flags:"))
            .expect("fdinfo names the flags");
        let flags = u32::from_str_radix(flags.trim(), 8).expect("the flags print in octal");
        assert!(
            flags & 0o4000 != 0,
            "the query handle is non-blocking, got flags {flags:o}"
        );
    }

    /// A copy runner that blocks like a wedged tmux server: two
    /// seconds asleep, then a success. A plain function item, so
    /// the worker thread owns it with no captured state.
    fn wedged_load(_: &str) -> std::io::Result<()> {
        std::thread::sleep(Duration::from_secs(2));
        Ok(())
    }

    /// The setting answer behind a blocked load: external, so the
    /// copy lands as a tmux copy once the wait ends.
    fn external_setting() -> std::io::Result<String> {
        Ok("external".to_string())
    }

    /// The terminal answer behind a blocked load: the sends go
    /// out, but the tmux route wins first here.
    fn ok_send(_: &[u8]) -> std::io::Result<()> {
        Ok(())
    }

    /// The test seam for [`spawn_copy`]: the same worker-thread
    /// shape with injected runners and the same sequence id, so a
    /// blocking fake proves the loop never waits on it and
    /// overlapping fakes prove a stale answer drops.
    #[cfg(test)]
    fn spawn_copy_with(
        tx: Sender<Event>,
        url: String,
        in_tmux: bool,
        seq: u64,
        run_load: fn(&str) -> std::io::Result<()>,
        read_clipboard: fn() -> std::io::Result<String>,
        write_terminal: fn(&[u8]) -> std::io::Result<()>,
    ) -> thread::JoinHandle<()> {
        thread::spawn(move || {
            let outcome = korapy_tui::clipboard::copy_to_clipboard(
                &url,
                in_tmux,
                &run_load,
                &read_clipboard,
                &write_terminal,
            );
            let _ = tx.send(Event::CopyDone { url, outcome, seq });
        })
    }

    #[test]
    fn a_blocked_copy_never_holds_the_key_loop() {
        // The review's failing case: a wedged tmux server holds
        // the copy for two seconds. Spawning returns at once, a
        // key sent after it is received before the copy answers,
        // and the answer still folds later.
        let (tx, rx) = mpsc::channel();
        let started = Instant::now();
        let _copy = spawn_copy_with(
            tx.clone(),
            "https://example.com/repo-a/38".to_string(),
            true,
            1,
            wedged_load,
            external_setting,
            ok_send,
        );
        assert!(
            started.elapsed() < Duration::from_secs(1),
            "spawning the copy never waits on the runner"
        );
        tx.send(Event::Key {
            key: "j".to_string(),
        })
        .expect("the loop channel takes keys during a copy");
        match rx.recv_timeout(Duration::from_millis(500)) {
            Ok(Event::Key { key }) => assert_eq!(key, "j"),
            other => panic!("a key sent during a copy arrives first, got {other:?}"),
        }
        match rx.recv_timeout(Duration::from_secs(10)) {
            Ok(Event::CopyDone { url, outcome, seq }) => {
                assert_eq!(url, "https://example.com/repo-a/38");
                assert_eq!(
                    outcome,
                    korapy_tui::clipboard::CopyOutcome::ViaTmux,
                    "the blocked copy still folds once the wait ends"
                );
                assert!(copy_is_current(1, seq), "the lone copy is current");
            }
            other => panic!("the blocked copy answers after its wait, got {other:?}"),
        }
    }

    /// A copy runner that answers slowly, like a loaded tmux
    /// server: fast enough to keep the suite quick, slow enough
    /// that a second `y` lands first.
    fn slow_load(_: &str) -> std::io::Result<()> {
        std::thread::sleep(Duration::from_millis(300));
        Ok(())
    }

    /// A copy runner that answers at once, like a tmux server
    /// with nothing else queued.
    fn fast_load(_: &str) -> std::io::Result<()> {
        Ok(())
    }

    #[test]
    fn a_stale_copy_never_overwrites_a_fresh_toast() {
        // The review's failing case: a slow copy for one `y`
        // answers after a fast copy for the next `y`. The loop
        // issues ids 1 then 2 and folds only the answer matching
        // the latest, so the toast keeps the fresh copy.
        use korapy_tui::app::{update, App};
        let (tx, rx) = mpsc::channel();
        let _slow = spawn_copy_with(
            tx.clone(),
            "https://example.com/slow".to_string(),
            true,
            1,
            slow_load,
            external_setting,
            ok_send,
        );
        let _fast = spawn_copy_with(
            tx.clone(),
            "https://example.com/fresh".to_string(),
            true,
            2,
            fast_load,
            external_setting,
            ok_send,
        );
        let latest = 2;
        let mut app = App::default();
        for _ in 0..2 {
            match rx.recv_timeout(Duration::from_secs(10)) {
                Ok(Event::CopyDone { url, outcome, seq }) => {
                    if !copy_is_current(latest, seq) {
                        continue;
                    }
                    update(&mut app, Event::CopyDone { url, outcome, seq });
                }
                other => panic!("both copies answer, got {other:?}"),
            }
        }
        assert_eq!(app.prompt_line(), None, "the prompt row stays clear");
        assert_eq!(
            app.toast.as_ref().map(|toast| toast.message.clone()),
            Some(korapy_tui::words::toast_copied_line(
                "https://example.com/fresh"
            )),
            "the stale answer never overwrites the fresh toast"
        );
    }

    fn response(status: &str, body: &str) -> Vec<u8> {
        format!(
            "HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .into_bytes()
    }

    /// A fake server routing by path: the version route reports
    /// `first_schema` on its first call and `later_schema` after,
    /// while the snapshot route always carries `snapshot_schema`.
    fn fake_version_then_snapshot(
        first_schema: u32,
        later_schema: u32,
        snapshot_schema: u32,
        calls: usize,
    ) -> (String, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let mut version_calls = 0;
            for _ in 0..calls {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    version_calls += 1;
                    let schema = if version_calls == 1 {
                        first_schema
                    } else {
                        later_schema
                    };
                    response(
                        "200 OK",
                        &format!("{{\"api\":1,\"schema_version\":{schema}}}"),
                    )
                } else {
                    response(
                        "200 OK",
                        &format!("{{\"schema_version\":{snapshot_schema}}}"),
                    )
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    /// A fake server scripting the rolling-upgrade gap: the startup
    /// version read reports the built schema, the snapshot already
    /// carries one newer, the first version re-check fails (the
    /// server is mid-restart), and the route answers again after.
    fn fake_flaky_version_recheck(built: u32) -> (String, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let mut version_calls = 0;
            // Startup version, snapshot, failed re-check, snapshot,
            // successful re-check: five connections in order.
            for _ in 0..5 {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    version_calls += 1;
                    if version_calls == 2 {
                        response("500 Internal Server Error", "")
                    } else if version_calls == 1 {
                        response(
                            "200 OK",
                            &format!("{{\"api\":1,\"schema_version\":{built}}}"),
                        )
                    } else {
                        response(
                            "200 OK",
                            &format!("{{\"api\":1,\"schema_version\":{}}}", built + 1),
                        )
                    }
                } else {
                    response("200 OK", &format!("{{\"schema_version\":{}}}", built + 1))
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    /// A fake server answering fixed statuses per route: the
    /// version route reports `version_status` (a 200 carries the
    /// built schema), the snapshot route reports `snapshot_status`
    /// (a 200 carries the built schema). A 401 on either route
    /// exercises the wrong-token wiring.
    fn fake_statuses(
        version_status: &str,
        snapshot_status: &str,
        calls: usize,
    ) -> (String, thread::JoinHandle<()>) {
        let built = constants::BUILT_SCHEMA_VERSION;
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let version_status = version_status.to_string();
        let snapshot_status = snapshot_status.to_string();
        let handle = thread::spawn(move || {
            for _ in 0..calls {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    if version_status == "200 OK" {
                        response(
                            "200 OK",
                            &format!("{{\"api\":1,\"schema_version\":{built}}}"),
                        )
                    } else {
                        response(&version_status, "{}")
                    }
                } else if snapshot_status == "200 OK" {
                    response("200 OK", &format!("{{\"schema_version\":{built}}}"))
                } else {
                    response(&snapshot_status, "{}")
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    /// A fake server answering a fixed version body once and a fixed
    /// snapshot body after: the version route carries `version_body`
    /// verbatim (an undecodable body exercises the version-decode
    /// path), the snapshot route carries `snapshot_schema`.
    fn fake_version_body_then_snapshot(
        version_body: &str,
        snapshot_schema: u32,
        calls: usize,
    ) -> (String, thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let version_body = version_body.to_string();
        let handle = thread::spawn(move || {
            for _ in 0..calls {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    response("200 OK", &version_body)
                } else {
                    response(
                        "200 OK",
                        &format!("{{\"schema_version\":{snapshot_schema}}}"),
                    )
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    /// A fake server scripting an API-major pair: the first version
    /// read reports `first_api` at the built schema, the snapshot
    /// carries `snapshot_schema`, and the second version read reports
    /// `later_api` at that same snapshot schema. The re-check fires
    /// only when the snapshot schema differs from the startup one,
    /// so a mid-poll mismatch test moves the schema exactly like the
    /// schema-move test does.
    fn fake_api_major_pair(
        first_api: u32,
        later_api: u32,
        snapshot_schema: u32,
        calls: usize,
    ) -> (String, thread::JoinHandle<()>) {
        let built = constants::BUILT_SCHEMA_VERSION;
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            let mut version_calls = 0;
            for _ in 0..calls {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    version_calls += 1;
                    let (api, schema) = if version_calls == 1 {
                        (first_api, built)
                    } else {
                        (later_api, snapshot_schema)
                    };
                    response(
                        "200 OK",
                        &format!("{{\"api\":{api},\"schema_version\":{schema}}}"),
                    )
                } else {
                    response(
                        "200 OK",
                        &format!("{{\"schema_version\":{snapshot_schema}}}"),
                    )
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    /// The `--plain` wiring short of printing: startup check, then
    /// the one poll with its version re-check folded in.
    fn plain_app(client: &Client) -> App {
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            server_addr: client.addr().to_string(),
            poll_s: constants::POLL_S_DEFAULT,
            ..Default::default()
        };
        assert!(matches!(startup_version(client, &mut app), Startup::Go));
        run_plain_poll(client, &mut app);
        app
    }

    #[test]
    fn plain_agents_selects_the_agents_table() {
        // `korapy-tui --plain agents` prints the Agents table once;
        // a bare `agents` positional opens the table instead of Home.
        // `PlainView` defaults to Home, so plain keeps printing Home
        // unless the word rides along.
        let argv = vec!["korapy-tui".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(!config.plain);
        assert_eq!(config.plain_view, PlainView::Home);
        let argv = vec!["korapy-tui".to_string(), "--plain".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(config.plain);
        assert_eq!(config.plain_view, PlainView::Home);
        let argv = vec![
            "korapy-tui".to_string(),
            "--plain".to_string(),
            "agents".to_string(),
        ];
        let config = parse_args(&argv).unwrap();
        assert!(config.plain);
        assert_eq!(config.plain_view, PlainView::Agents);
        let argv = vec!["korapy-tui".to_string(), "agents".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(!config.plain);
        assert_eq!(config.plain_view, PlainView::Agents);
    }

    #[test]
    fn plain_log_takes_a_repo_number_ref() {
        // `--plain log <ref>` prints one ticket's ladder; a bad ref
        // or a missing value is a usage error, and a bare `log`
        // without `--plain` is one too (the ladder has no
        // interactive starter).
        let argv = vec![
            "korapy-tui".to_string(),
            "--plain".to_string(),
            "log".to_string(),
            "repo-a#41".to_string(),
        ];
        let config = parse_args(&argv).unwrap();
        assert!(config.plain);
        assert_eq!(config.plain_view, PlainView::Log("repo-a#41".to_string()));
        let argv = vec![
            "korapy-tui".to_string(),
            "log".to_string(),
            "repo-a#41".to_string(),
            "--plain".to_string(),
        ];
        let config = parse_args(&argv).unwrap();
        assert_eq!(config.plain_view, PlainView::Log("repo-a#41".to_string()));
        for argv in [
            vec![
                "korapy-tui".to_string(),
                "--plain".to_string(),
                "log".to_string(),
            ],
            vec![
                "korapy-tui".to_string(),
                "--plain".to_string(),
                "log".to_string(),
                "repo-a".to_string(),
            ],
            vec![
                "korapy-tui".to_string(),
                "--plain".to_string(),
                "log".to_string(),
                "repo-a#0".to_string(),
            ],
            vec![
                "korapy-tui".to_string(),
                "log".to_string(),
                "repo-a#41".to_string(),
            ],
        ] {
            assert!(parse_args(&argv).is_err(), "rejects {argv:?}");
        }
    }

    #[test]
    fn plain_log_prints_the_ladder_with_the_now_step_bold() {
        // `--plain log <ref>` prints the header, the now line and
        // the table with no box and no cut text; the now step reads
        // bold (plain carries no colour), and a missing timeline
        // reads the older-data note. Exit 0 with data.
        use korapy_tui::model::{AgentRow, FleetHeader, Section, Snapshot};
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(10_000.0),
                ..Default::default()
            }),
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                started_at: Some(9_900.0),
                activity: Some("running the checks".to_string()),
                started_by: Some("loop".to_string()),
                ..Default::default()
            }])),
            tickets: Some(Section::Data(serde_json::json!([{
                "repo": "repo-a",
                "number": 41,
                "title": "Sync the board twice",
                "project": "proj-a",
                "stage": "working",
                "round": 1,
                "blocked_by": [],
                "pull": null,
                "since": 9_900.0,
                "wait": null,
            }]))),
            ..Default::default()
        };
        let app = App {
            snapshot: Some(snapshot),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            ..Default::default()
        };
        let view = PlainView::Log("repo-a#41".to_string());
        let (text, code) = plain_result(&app, false, view);
        assert_eq!(code, 0);
        assert!(
            text.contains("Sync the board twice (repo-a#41)"),
            "the header names title and ref, got {text:?}"
        );
        assert!(
            text.contains("Now: Worker running, running the checks, started by loop"),
            "the now line names the step, got {text:?}"
        );
        assert!(
            text.contains("STATE") && text.contains("DETAIL"),
            "the table heads print, got {text:?}"
        );
        assert!(
            text.contains("Taken by a worker"),
            "the ladder prints, got {text:?}"
        );
        assert!(
            text.contains("older data (timeline unavailable)"),
            "a missing timeline reads the note, got {text:?}"
        );
        assert!(
            !text.contains("\u{1b}"),
            "a piped print carries no escapes, got {text:?}"
        );
        let bolded = korapy_tui::render::plain_log_lines(&app, false, "repo-a#41", None, true)
            .expect("the ticket reads");
        assert!(
            bolded.iter().any(|line| line.contains("\u{1b}[1m")),
            "the now step reads bold on a colour terminal, got {bolded:?}"
        );
        assert!(
            !text.contains("claim"),
            "the claim word never reaches plain, got {text:?}"
        );
        let ascii = plain_result(&app, true, PlainView::Log("repo-a#41".to_string()));
        assert!(
            ascii.0.contains("> now"),
            "ascii maps the now glyph, got {:?}",
            ascii.0
        );
        assert_eq!(
            plain_result(&app, false, PlainView::Log("repo-a#404".to_string())),
            (korapy_tui::popup::NO_LOG_YET.to_string(), 1),
            "an unknown ticket reads no log yet with exit 1, like the live path"
        );
    }

    #[test]
    fn plain_peek_selects_the_peek_pane() {
        // `korapy-tui --plain peek` prints the selected agent's peek
        // once; the bare positional parses (it only takes effect
        // with `--plain`: there is no interactive peek screen).
        let argv = vec![
            "korapy-tui".to_string(),
            "--plain".to_string(),
            "peek".to_string(),
        ];
        let config = parse_args(&argv).unwrap();
        assert!(config.plain);
        assert_eq!(config.plain_view, PlainView::Peek);
        let argv = vec!["korapy-tui".to_string(), "peek".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(!config.plain);
        assert_eq!(config.plain_view, PlainView::Peek);
    }

    /// A fake server scripting the `--plain peek` path: startup
    /// version, one snapshot poll with a listed agent, then the one
    /// peek fetch for that agent. The peek carries a says line and a
    /// folded result, like the ticket's captured stream, with the
    /// serve contract's head marks on every row, plus a mark-less
    /// same-stamp `result` pair proving the compat path splits.
    fn fake_snapshot_then_peek() -> (String, thread::JoinHandle<()>) {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        let built = constants::BUILT_SCHEMA_VERSION;
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let handle = thread::spawn(move || {
            for _ in 0..3 {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let answer = if first.starts_with("GET /v1/version ") {
                    response(
                        "200 OK",
                        &format!("{{\"api\":1,\"schema_version\":{built}}}"),
                    )
                } else if first.starts_with("GET /v1/peek") {
                    response(
                        "200 OK",
                        "{\"peek\":{\"state\":\"ready\",\"lines\":[\
                        {\"at\":\"2026-11-07T19:40:01-03:00\",\"kind\":\"bash\",\
                        \"text\":\"{\\\"command\\\": \\\"make test\\\"}\",\"head\":true},\
                        {\"at\":\"2026-11-07T19:40:02-03:00\",\"kind\":\"result\",\
                        \"text\":\"-> bash | success\",\"head\":true},\
                        {\"at\":\"2026-11-07T19:40:02-03:00\",\"kind\":\"result\",\
                        \"text\":\"line 0 ok\",\"head\":false},\
                        {\"at\":\"2026-11-07T19:40:03-03:00\",\"kind\":\"result\",\
                        \"text\":\"-> bash | success\"},\
                        {\"at\":\"2026-11-07T19:40:03-03:00\",\"kind\":\"result\",\
                        \"text\":\"-> edit | success\"}],\"truncated\":false}}",
                    )
                } else {
                    response(
                        "200 OK",
                        &format!(
                            "{{\"schema_version\":{built},\"agents\":[{{\"id\":\"agent-a9\",\
                            \"repo\":\"repo-a\",\"number\":41,\"role\":\"worker\",\
                            \"status\":\"running\",\"model\":\"m1\"}}]}}"
                        ),
                    )
                };
                stream.write_all(&answer).unwrap();
            }
        });
        (addr, handle)
    }

    #[test]
    fn plain_peek_fetches_the_selected_agents_peek() {
        // The real `--plain peek` path, not a hand-built `App`: the
        // startup poll reclamps the selection, one peek fetch folds
        // into the pane, and the print shows the same rows the panes
        // show. A preset `App` would pass while the shipped path
        // printed nothing.
        let (addr, handle) = fake_snapshot_then_peek();
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            server_addr: client.addr().to_string(),
            poll_s: constants::POLL_S_DEFAULT,
            ..Default::default()
        };
        assert!(matches!(startup_version(&client, &mut app), Startup::Go));
        run_plain_poll(&client, &mut app);
        run_plain_peek(&client, &mut app);
        let (text, code) = plain_result(&app, false, PlainView::Peek);
        handle.join().unwrap();
        assert_eq!(code, 0);
        assert!(
            text.contains("19:40:01 bash     {\"command\": \"make test\"}"),
            "the tool call reaches the print, got {text:?}"
        );
        assert!(
            text.contains("19:40:02 result   -> bash | success +1 line"),
            "the folded result reaches the print, got {text:?}"
        );
        assert!(
            text.contains("19:40:03 result   -> bash | success"),
            "the first mark-less summary opens its entry, got {text:?}"
        );
        assert!(
            text.contains("19:40:03 result   -> edit | success"),
            "the second mark-less summary splits, got {text:?}"
        );
    }

    #[test]
    fn plain_peek_prints_the_same_rows_without_a_box() {
        // The peek print over a synthetic snapshot: the target title
        // plus the same laid-out rows the panes show (time and kind
        // columns, the folded result, no box chrome), exit 0.
        use korapy_tui::model::{AgentRow, PeekDoc, PeekLine, Section, Snapshot};
        let snapshot = Snapshot {
            agents: Some(Section::Data(vec![AgentRow {
                id: Some("agent-a9".to_string()),
                repo: Some("repo-a".to_string()),
                number: Some(41),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                model: Some("model-x".to_string()),
                activity: Some("running the board sync".to_string()),
                ..Default::default()
            }])),
            ..Default::default()
        };
        let line = |at: &str, kind: &str, head: bool, text: &str| PeekLine {
            at: at.to_string(),
            kind: kind.to_string(),
            text: text.to_string(),
            head,
        };
        let app = App {
            snapshot: Some(snapshot),
            selected: Some("agent-a9".to_string()),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            peek: korapy_tui::peek::PeekState {
                open: true,
                shown: Some(korapy_tui::peek::PeekTarget {
                    id: "agent-a9".to_string(),
                    repo: "repo-a".to_string(),
                    number: 41,
                    role: Some("worker".to_string()),
                }),
                doc: Some(PeekDoc {
                    state: "ready".to_string(),
                    lines: vec![
                        line("2026-11-07T19:40:00-03:00", "says", true, "Working on it."),
                        line(
                            "2026-11-07T19:40:01-03:00",
                            "bash",
                            true,
                            "{\"command\": \"make test\"}",
                        ),
                        line(
                            "2026-11-07T19:40:02-03:00",
                            "result",
                            true,
                            "-> bash | success",
                        ),
                        line("2026-11-07T19:40:02-03:00", "result", false, "line 0 ok"),
                        line("2026-11-07T19:40:02-03:00", "result", false, "line 1 ok"),
                    ],
                    truncated: true,
                }),
                ..Default::default()
            },
            ..Default::default()
        };
        let (text, code) = plain_result(&app, false, PlainView::Peek);
        assert_eq!(code, 0);
        let rows: Vec<&str> = text.lines().collect();
        assert_eq!(rows[0], "Peek: running the board sync (following)");
        assert_eq!(rows[1], "Older lines are in the session file.");
        assert_eq!(rows[2], "19:40:00 says     Working on it.");
        assert_eq!(rows[3], "\u{2500}".repeat(80));
        assert_eq!(rows[4], "19:40:01 bash     {\"command\": \"make test\"}");
        assert_eq!(rows[5], "\u{2500}".repeat(80));
        assert_eq!(rows[6], "19:40:02 result   -> bash | success +2 lines");
        assert!(
            !text.contains("┏") && !text.contains("┗"),
            "no box chrome in plain, got {text:?}"
        );
    }

    #[test]
    fn plain_agents_prints_the_lowercase_table() {
        // The Agents print over a synthetic snapshot (built inline
        // so the test reads no repo file): the lowercase heads, the
        // starter words, uncut titles and the live-then-dead row
        // order, exit 0 with data.
        use korapy_tui::model::{AgentRow, FleetHeader, Section, Snapshot};
        let row = |id: &str, status: &str| AgentRow {
            id: Some(id.to_string()),
            project: Some("proj-a".to_string()),
            repo: Some("repo-a".to_string()),
            number: Some(41),
            role: Some("worker".to_string()),
            model: Some("m1".to_string()),
            status: Some(status.to_string()),
            started_at: Some(100.0),
            activity: Some("working".to_string()),
            title: Some("a very long title that no ruled table would ever fit whole".to_string()),
            ..Default::default()
        };
        let snapshot = Snapshot {
            fleet_header: Some(FleetHeader {
                host: Some("host-1".to_string()),
                now: Some(10_000.0),
                ..Default::default()
            }),
            agents: Some(Section::Data(vec![
                row("hand-1", "running"),
                row("coord-2", "failed"),
            ])),
            agents_summary: Some(Section::Data(serde_json::json!({
                "by_role": {"worker": 2},
                "by_status": {"running": 1, "failed": 1},
            }))),
            capacity: Some(Section::Data(serde_json::json!({
                "total_cap": 10,
                "live": 2,
                "by_project": {"proj-a": 2},
            }))),
            ..Default::default()
        };
        let app = App {
            snapshot: Some(snapshot),
            footer: Some(Footer::Ok {
                age_s: 3,
                read_s: None,
            }),
            ..Default::default()
        };
        let (text, code) = plain_result(&app, false, PlainView::Agents);
        assert_eq!(code, 0);
        assert!(
            text.contains("ticket    project role   started by  running model doing   title"),
            "the lowercase heads print padded to the widest cell, got {text:?}"
        );
        assert!(
            text.contains("repo-a#41 proj-a  worker hand        2h45    m1    working a very long"),
            "row columns pad to the widest cell, got {text:?}"
        );
        assert!(
            text.contains("2 of 10 slots | 2 workers | proj-a 2"),
            "the same header counts line prints, got {text:?}"
        );
        assert!(
            text.contains("a very long title that no ruled table would ever fit whole"),
            "titles never cut, got {text:?}"
        );
        assert!(
            text.contains("hand") && text.contains("coordinator"),
            "starter words print, got {text:?}"
        );
        let live = text.find(" hand ").unwrap_or(usize::MAX);
        let dead = text.find("coordinator").unwrap_or(usize::MAX);
        assert!(
            live < dead,
            "live rows lead, dead rows follow, got {text:?}"
        );
    }

    #[test]
    fn the_saved_copy_flags_parse_and_default_to_a_live_start() {
        // `--no-saved-copy` and `--verbose` parse; the default start
        // keeps the saved copy enabled.
        let argv = vec!["korapy-tui".to_string(), "--no-saved-copy".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(config.no_saved_copy);
        assert!(!Saver::new(&config).enabled);
        let argv = vec!["korapy-tui".to_string(), "--verbose".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(config.verbose);
        assert!(Saver::new(&config).enabled);
        let argv = vec!["korapy-tui".to_string()];
        let config = parse_args(&argv).unwrap();
        assert!(!config.no_saved_copy && !config.verbose);
        assert!(Saver::new(&config).enabled);
    }

    #[test]
    fn only_good_snapshots_may_refresh_the_saved_copy() {
        // A failed poll keeps the old snapshot on screen through
        // `note_unreachable`: the loop must not refresh the copy
        // for it, or hour-old data would re-date as fresh and the
        // next start would show `saved copy, just now`. Every other
        // event (keys, ticks, failed polls, startup probes with no
        // good first poll) skips the write too.
        let fresh = || {
            Event::Fetched(Ok(SnapshotFetch::Fresh {
                snapshot: Box::new(korapy_tui::model::Snapshot::default()),
                etag: None,
                read_s: 0,
            }))
        };
        assert!(carried_good_snapshot(&fresh()));
        assert!(carried_good_snapshot(&Event::Fetched(Ok(
            SnapshotFetch::NotModified
        ))));
        assert!(carried_good_snapshot(&Event::Started {
            version: None,
            fetch: Some(Ok(SnapshotFetch::NotModified)),
        }));
        assert!(!carried_good_snapshot(&Event::Fetched(Err(
            ClientError::Down("refused".to_string())
        ))));
        assert!(!carried_good_snapshot(&Event::Fetched(Err(
            ClientError::Slow {
                elapsed_s: 6,
                detail: "slow".to_string(),
            }
        ))));
        assert!(!carried_good_snapshot(&Event::Fetched(Err(
            ClientError::Warming
        ))));
        assert!(!carried_good_snapshot(&Event::Started {
            version: None,
            fetch: Some(Err(ClientError::Down("refused".to_string()))),
        }));
        assert!(!carried_good_snapshot(&Event::Started {
            version: None,
            fetch: None,
        }));
        assert!(!carried_good_snapshot(&Event::Tick { now_epoch_s: 0 }));
    }

    #[test]
    fn the_saved_stamp_is_the_data_age_clamped_to_the_clock() {
        // The stamp is a pure function of the snapshot's own `now`
        // and the clock: old data keeps its age, a server ahead of
        // the clock clamps (never a future-dated copy), and a
        // snapshot with no time falls back to the clock.
        let snap = |now: Option<f64>| korapy_tui::model::Snapshot {
            fleet_header: Some(korapy_tui::model::FleetHeader {
                now,
                ..Default::default()
            }),
            ..Default::default()
        };
        assert_eq!(saved_built_at(&snap(Some(900.0)), 1000), 900);
        assert_eq!(
            saved_built_at(&snap(Some(1200.0)), 1000),
            1000,
            "a server ahead of the clock never lands a future-dated copy"
        );
        assert_eq!(saved_built_at(&snap(None), 1000), 1000);
        assert_eq!(
            saved_built_at(&korapy_tui::model::Snapshot::default(), 1000),
            1000
        );
    }

    /// One test's saver environment: the cache override points at a
    /// unique temp root, so parallel tests never share state.
    fn saver_env(name: &str) -> (korapy_tui::saved::Env, std::path::PathBuf) {
        let root = std::env::temp_dir().join(format!("korapy-saver-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let env = korapy_tui::saved::Env {
            korapy_cache: Some(root.to_str().unwrap().to_string()),
            xdg_cache_home: None,
            home: None,
            no_saved_copy: None,
        };
        (env, root)
    }

    #[test]
    fn good_not_modified_and_errors_keep_the_data_age() {
        // The data-honesty case: the server serves an hour-old build
        // (its own `now` is old) while rebuilds fail under the same
        // ETag. Driving the saver the way the loop does (write only
        // when `carried_good_snapshot` holds) keeps the file's build
        // time fixed across good, NotModified, error, error, so the
        // next start reads `saved copy, 1h`, never `just now`.
        let data_now = unix_now().saturating_sub(3600);
        let addr = "127.0.0.1:8420";
        let (env, root) = saver_env("data-age");
        let mut app = App::default();
        app.snapshot = Some(korapy_tui::model::Snapshot {
            fleet_header: Some(korapy_tui::model::FleetHeader {
                now: Some(data_now as f64),
                host: Some("host-1".to_string()),
                ..Default::default()
            }),
            ..Default::default()
        });
        let mut saver = Saver {
            enabled: true,
            verbose: false,
            last: None,
            env: env.clone(),
        };
        let built = || {
            korapy_tui::saved::load(addr, &env, unix_now(), false)
                .expect("the copy reads")
                .1
        };
        // Good: the first good snapshot lands the copy stamped with
        // the data's age, not the clock.
        let good = Event::Fetched(Ok(SnapshotFetch::Fresh {
            snapshot: Box::new(korapy_tui::model::Snapshot::default()),
            etag: None,
            read_s: 0,
        }));
        assert!(carried_good_snapshot(&good));
        saver.maybe_write(addr, &app);
        assert_eq!(built(), data_now);
        // NotModified: the server still answers, but the snapshot is
        // the same hour-old build, so the build time must not move.
        saver.last = None;
        let not_modified = Event::Fetched(Ok(SnapshotFetch::NotModified));
        assert!(carried_good_snapshot(&not_modified));
        saver.maybe_write(addr, &app);
        assert_eq!(built(), data_now, "a 304 must not re-date old data");
        // Error, error: the loop calls no write for events that
        // carried no good snapshot, so the file keeps the data age.
        for event in [
            Event::Fetched(Err(ClientError::Down("refused".to_string()))),
            Event::Fetched(Err(ClientError::Warming)),
        ] {
            assert!(!carried_good_snapshot(&event));
        }
        assert_eq!(built(), data_now);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn version_flag_parses_and_unknown_flags_fail() {
        // T6: the release export. `--version` parses so `main`
        // prints the crate-plus-pair line and exits 0; an unknown
        // flag stays a usage error (exit 4 at the call site).
        let argv = vec!["korapy-tui".to_string(), "--version".to_string()];
        assert!(parse_args(&argv).unwrap().version);
        let argv = vec!["korapy-tui".to_string()];
        assert!(!parse_args(&argv).unwrap().version);
        let argv = vec!["korapy-tui".to_string(), "--stream".to_string()];
        assert!(parse_args(&argv).is_err());
    }

    #[test]
    fn help_flag_lists_every_flag() {
        // `--help` parses (exit 0 at the call site) and its text
        // names every flag, matching `tui/README.md`.
        let argv = vec!["korapy-tui".to_string(), "--help".to_string()];
        assert!(parse_args(&argv).unwrap().help);
        let argv = vec!["korapy-tui".to_string()];
        assert!(!parse_args(&argv).unwrap().help);
        let text = help_text();
        for flag in [
            "--addr",
            "--poll-s",
            "--connect-timeout-s",
            "--read-timeout-s",
            "--plain",
            "--ascii",
            "--theme",
            "--color",
            "--no-saved-copy",
            "--verbose",
            "--version",
            "--help",
        ] {
            assert!(
                text.contains(flag),
                "--help names every flag, missing {flag}, got {text:?}"
            );
        }
        // The README's Flags section names the same flags with the
        // same defaults, so the two can never disagree.
        let root = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let readme = std::fs::read_to_string(root.join("README.md")).expect("tui README reads");
        for flag in [
            "--addr HOST:PORT",
            "--poll-s SECS",
            "--connect-timeout-s",
            "--read-timeout-s",
            "--plain",
            "--ascii",
            "--theme",
            "--color auto|16|256|truecolor",
            "--no-saved-copy",
            "--verbose",
            "--version",
            "--help",
        ] {
            assert!(
                readme.contains(flag),
                "the README names {flag}, matching --help"
            );
        }
        assert!(
            readme.contains("127.0.0.1:8420") && readme.contains("(default 5)"),
            "the README names the same defaults, got {readme:?}"
        );
    }

    #[test]
    fn timeout_flags_parse_with_documented_defaults() {
        // The connect and read timeouts are flags with documented
        // defaults (3 s connect, 5 s read): a slow server reads as
        // slow, and the operator tunes the bound without rebuilding.
        let argv = vec!["korapy-tui".to_string()];
        let config = parse_args(&argv).unwrap();
        assert_eq!(config.connect_timeout_s, 3);
        assert_eq!(config.read_timeout_s, 5);
        let argv = vec![
            "korapy-tui".to_string(),
            "--connect-timeout-s".to_string(),
            "1".to_string(),
            "--read-timeout-s".to_string(),
            "10".to_string(),
        ];
        let config = parse_args(&argv).unwrap();
        assert_eq!(config.connect_timeout_s, 1);
        assert_eq!(config.read_timeout_s, 10);
        for argv in [
            vec!["korapy-tui", "--connect-timeout-s", "0"],
            vec!["korapy-tui", "--read-timeout-s", "0"],
            vec!["korapy-tui", "--read-timeout-s", "abc"],
        ] {
            let argv: Vec<String> = argv.iter().map(|s| s.to_string()).collect();
            assert!(parse_args(&argv).is_err());
        }
        let text = help_text();
        assert!(text.contains("--connect-timeout-s"));
        assert!(text.contains("--read-timeout-s"));
    }

    #[test]
    fn color_flag_parses_with_auto_default() {
        // `--color auto|16|256|truecolor`: auto is the default (the
        // 16 named colours unless COLORTERM names truecolor), and
        // anything else is a usage error at startup (exit 4).
        let argv = vec!["korapy-tui".to_string()];
        assert_eq!(parse_args(&argv).unwrap().color, "auto");
        for flag in ["auto", "16", "256", "truecolor"] {
            let argv = vec![
                "korapy-tui".to_string(),
                "--color".to_string(),
                flag.to_string(),
            ];
            assert_eq!(parse_args(&argv).unwrap().color, flag);
        }
        for argv in [
            vec!["korapy-tui", "--color", "256color"],
            vec!["korapy-tui", "--color"],
        ] {
            let argv: Vec<String> = argv.iter().map(|s| s.to_string()).collect();
            assert!(parse_args(&argv).is_err());
        }
        let text = help_text();
        assert!(text.contains("--color auto|16|256|truecolor"));
    }

    #[test]
    fn plain_against_a_dead_port_exits_3() {
        // End to end against nothing listening: the startup version
        // read fails, the plain path prints the down line and exits
        // 3, exactly like the unreachable-server contract.
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        drop(listener);
        let client = Client::loopback(&addr).expect("loopback client");
        let mut saver = Saver {
            enabled: false,
            verbose: false,
            last: None,
            env: korapy_tui::saved::Env::default(),
        };
        let choice = theme::ColorChoice {
            depth: theme::ColorDepth::None,
            theme: Theme::Dark,
            query_background: false,
            reason: "test".to_string(),
        };
        assert_eq!(
            run_plain(
                &client,
                false,
                &choice,
                Theme::Dark,
                constants::POLL_S_DEFAULT,
                PlainView::Home,
                &mut saver,
            ),
            3
        );
    }

    #[test]
    fn plain_with_an_undecodable_version_still_prints_home() {
        // The ticket's failing shape: the version route answers 200
        // with a body the client cannot decode while `/v1/snapshot`
        // is healthy. `--plain` still polls the snapshot and prints
        // Home (exit 0): a version decode never reads as unreachable.
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_version_body_then_snapshot("not json", built, 2);
        let client = Client::loopback(&addr).unwrap();
        let mut saver = Saver {
            enabled: false,
            verbose: false,
            last: None,
            env: korapy_tui::saved::Env::default(),
        };
        let choice = theme::ColorChoice {
            depth: theme::ColorDepth::None,
            theme: Theme::Dark,
            query_background: false,
            reason: "test".to_string(),
        };
        assert_eq!(
            run_plain(
                &client,
                false,
                &choice,
                Theme::Dark,
                constants::POLL_S_DEFAULT,
                PlainView::Home,
                &mut saver,
            ),
            0,
            "a version decode still polls the snapshot"
        );
        handle.join().unwrap();
    }

    #[test]
    fn plain_rechecks_the_version_when_the_snapshot_moves_schema() {
        // Version reads the built schema at startup, the snapshot
        // carries one newer, the re-check confirms it: the plain path
        // must warn, exactly like the interactive loop, instead of
        // absorbing the move into an `Ok` footer.
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_version_then_snapshot(built, built + 1, built + 1, 3);
        let client = Client::loopback(&addr).unwrap();
        let app = plain_app(&client);
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "a moved schema warns, got {:?}",
            app.footer
        );
        handle.join().unwrap();
    }

    #[test]
    fn plain_keeps_the_startup_warning_when_nothing_moves() {
        // Startup already warned one schema above the build and the
        // snapshot carries the same schema: no re-check, and the
        // warning line names the schema the startup read, never a
        // stale one.
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_version_then_snapshot(built + 1, built + 1, built + 1, 2);
        let client = Client::loopback(&addr).unwrap();
        let app = plain_app(&client);
        match &app.footer {
            Some(Footer::SchemaWarning { line, .. }) => assert!(
                line.contains(&format!("server {}", built + 1)),
                "the warned-about schema stays on screen, got {line:?}"
            ),
            other => panic!("the startup warning stands, got {other:?}"),
        }
        handle.join().unwrap();
    }

    #[test]
    fn plain_startup_refusal_reports_the_api_mismatch() {
        // The version route reports an API major past the built one:
        // the startup check refuses fleet data at once, and the
        // finished state is the refusal line (exit 0), never a
        // snapshot poll or the down line.
        let server_api = constants::BUILT_API_VERSION + 1;
        let (addr, handle) =
            fake_api_major_pair(server_api, server_api, constants::BUILT_SCHEMA_VERSION, 1);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            server_addr: client.addr().to_string(),
            poll_s: constants::POLL_S_DEFAULT,
            ..Default::default()
        };
        assert!(matches!(
            startup_version(&client, &mut app),
            Startup::Refused(_)
        ));
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "a refused startup keeps the refusal footer, got {:?}",
            app.footer
        );
        let (line, code) = plain_result(&app, false, PlainView::Home);
        assert_eq!(
            line,
            words::api_mismatch_line(constants::BUILT_API_VERSION, server_api)
        );
        assert_eq!(code, 0);
        handle.join().unwrap();
    }

    #[test]
    fn plain_mid_poll_api_major_mismatch_refuses() {
        // Startup matches the built pair but the snapshot carries a
        // newer schema, so `--plain` re-checks the version route like
        // the interactive loop: the re-check reports a new API major,
        // the stored fleet data is dropped, and the finished state is
        // the refusal line (exit 0), never the panes the poll stored.
        let built = constants::BUILT_SCHEMA_VERSION;
        let server_api = constants::BUILT_API_VERSION + 1;
        let (addr, handle) =
            fake_api_major_pair(constants::BUILT_API_VERSION, server_api, built + 1, 3);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            server_addr: client.addr().to_string(),
            poll_s: constants::POLL_S_DEFAULT,
            ..Default::default()
        };
        assert!(matches!(startup_version(&client, &mut app), Startup::Go));
        run_plain_poll(&client, &mut app);
        assert!(
            matches!(app.footer, Some(Footer::ApiMismatch { .. })),
            "a mid-poll API-major change refuses, got {:?}",
            app.footer
        );
        assert!(app.snapshot.is_none(), "refused fleet data never renders");
        let (line, code) = plain_result(&app, false, PlainView::Home);
        assert_eq!(
            line,
            words::api_mismatch_line(constants::BUILT_API_VERSION, server_api)
        );
        assert_eq!(code, 0);
        handle.join().unwrap();
    }

    #[test]
    fn a_failed_recheck_re_arms_the_next_poll_through_the_wiring() {
        // Rolling upgrade mid-restart, through the real wiring: the
        // startup version read reports the built schema, the first
        // snapshot already carries one newer, and the re-check hits
        // a 500. The move must stay pending (last_schema reset
        // toward the build) instead of settling on a permanent ok,
        // so the next poll re-emits the re-check and the answering
        // route lands the warning.
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_flaky_version_recheck(built);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            ..Default::default()
        };
        assert!(matches!(startup_version(&client, &mut app), Startup::Go));
        run_plain_poll(&client, &mut app);
        assert!(app.snapshot.is_some(), "the stored data stays on screen");
        assert!(
            matches!(app.footer, Some(Footer::Ok { .. })),
            "a failed re-check cannot warn yet, got {:?}",
            app.footer
        );
        assert_eq!(
            app.last_schema,
            Some(built),
            "the failed re-check re-arms toward the build"
        );
        run_plain_poll(&client, &mut app);
        assert!(
            matches!(app.footer, Some(Footer::SchemaWarning { .. })),
            "the retried re-check warns, got {:?}",
            app.footer
        );
        handle.join().unwrap();
    }

    #[test]
    fn plain_stays_ok_when_both_reads_match_the_build() {
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_version_then_snapshot(built, built, built, 2);
        let client = Client::loopback(&addr).unwrap();
        let app = plain_app(&client);
        assert!(
            matches!(app.footer, Some(Footer::Ok { .. })),
            "matching reads stay ok, got {:?}",
            app.footer
        );
        handle.join().unwrap();
    }

    #[test]
    fn startup_401_keeps_wrong_token_not_down() {
        // A 401 on the version route is the wrong token, not a down
        // server: the footer keeps its own sentence on both paths
        // instead of degrading to the down state.
        let (addr, handle) = fake_statuses("401 Unauthorized", "401 Unauthorized", 1);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            ..Default::default()
        };
        assert!(
            matches!(startup_version(&client, &mut app), Startup::WrongToken),
            "a version-route 401 is WrongToken, got {:?}",
            app.footer
        );
        assert_eq!(app.footer, Some(Footer::WrongToken));
        handle.join().unwrap();
    }

    #[test]
    fn plain_401_at_startup_prints_wrong_token() {
        // The version route 401s, so `--plain` never polls the
        // snapshot: the line is the wrong-token sentence (exit 3),
        // never the down/never line.
        let (addr, handle) = fake_statuses("401 Unauthorized", "401 Unauthorized", 1);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            ..Default::default()
        };
        assert!(matches!(
            startup_version(&client, &mut app),
            Startup::WrongToken
        ));
        let (line, code) = plain_result(&app, false, PlainView::Home);
        assert_eq!(line, words::WRONG_TOKEN);
        assert_eq!(code, 3);
        handle.join().unwrap();
    }

    #[test]
    fn plain_401_on_the_snapshot_poll_prints_wrong_token() {
        // Startup succeeds but the snapshot poll 401s: the plain
        // line is still the wrong-token sentence (exit 3), never the
        // down/never line the two paths disagreed on.
        let (addr, handle) = fake_statuses("200 OK", "401 Unauthorized", 2);
        let client = Client::loopback(&addr).unwrap();
        let mut app = App {
            footer: Some(Footer::Waiting {
                addr: client.addr().to_string(),
            }),
            ..Default::default()
        };
        assert!(matches!(startup_version(&client, &mut app), Startup::Go));
        run_plain_poll(&client, &mut app);
        assert_eq!(app.footer, Some(Footer::WrongToken));
        assert!(app.snapshot.is_none());
        let (line, code) = plain_result(&app, false, PlainView::Home);
        assert_eq!(line, words::WRONG_TOKEN);
        assert_eq!(code, 3);
        handle.join().unwrap();
    }

    #[test]
    fn plain_result_pins_each_empty_screen_line() {
        // The finished-state table behind `--plain` with no data:
        // refusal keeps its line with exit 0, waiting reads down
        // with exit 3, and a 401 reads the wrong-token sentence
        // with exit 3.
        let mut waiting = App {
            footer: Some(Footer::Waiting {
                addr: "127.0.0.1:8420".to_string(),
            }),
            ..Default::default()
        };
        assert_eq!(
            plain_result(&waiting, false, PlainView::Home),
            (words::down_line(words::NEVER), 3)
        );
        waiting.footer = Some(Footer::WrongToken);
        assert_eq!(
            plain_result(&waiting, false, PlainView::Home),
            (words::WRONG_TOKEN.to_string(), 3)
        );
        let refusal = words::api_mismatch_line(1, 2);
        waiting.footer = Some(Footer::ApiMismatch {
            line: refusal.clone(),
        });
        assert_eq!(plain_result(&waiting, false, PlainView::Home), (refusal, 0));
        waiting.footer = Some(Footer::BadSnapshot {
            age_s: 0,
            addr: Some("127.0.0.1:8420".to_string()),
            detail: "expected value".to_string(),
        });
        let (line, code) = plain_result(&waiting, false, PlainView::Home);
        assert_eq!(code, 3);
        assert!(
            line.contains("The server answered, but the TUI could not read its answer"),
            "a cold bad snapshot names the unreadable answer, got {line:?}"
        );
        assert!(
            line.contains("expected value") && line.contains("127.0.0.1:8420"),
            "a cold bad snapshot names the reason and the address, got {line:?}"
        );
        assert!(
            !line.contains("Cannot reach") && !line.contains("unreachable"),
            "unreadable data never reads as unreachable, got {line:?}"
        );
        assert_eq!(
            verbose_bad_answer_note(&waiting),
            Some(format!("korapy-tui: {line}")),
            "verbose prints the same reasoned sentence to stderr"
        );
        waiting.footer = Some(Footer::Down {
            age_s: 0,
            addr: Some("127.0.0.1:8420".to_string()),
        });
        assert_eq!(
            verbose_bad_answer_note(&waiting),
            None,
            "verbose prints no answer note for an unreachable server"
        );
    }

    #[test]
    fn plain_prints_home_once_with_data_and_names_down_when_stale() {
        // A live read prints the Home view once as plain lines
        // (exit 0): the verdict sentence and the server-sent rows,
        // one line per row. A stale read keeps the panes and names
        // the down age beside them (still exit 0, the data is real).
        let built = constants::BUILT_SCHEMA_VERSION;
        let (addr, handle) = fake_version_then_snapshot(built, built, built, 2);
        let client = Client::loopback(&addr).unwrap();
        let app = plain_app(&client);
        let (text, code) = plain_result(&app, false, PlainView::Home);
        assert_eq!(code, 0);
        for marker in [
            "unknown host",
            "Needs you",
            "Running now",
            "The list failed to build.",
        ] {
            assert!(
                text.contains(marker),
                "plain prints the Home view, got {text:?}"
            );
        }
        assert!(
            !text.contains("Cannot reach the server"),
            "a live read names no down age, got {text:?}"
        );
        handle.join().unwrap();
        let mut stale = app_with_stale_read();
        stale.footer = Some(Footer::Down {
            age_s: 40,
            addr: None,
        });
        let (text, code) = plain_result(&stale, false, PlainView::Home);
        assert_eq!(code, 0);
        assert!(
            text.contains("Cannot reach the server") && text.contains("Running now"),
            "a stale read keeps the panes and names the down age, got {text:?}"
        );
        assert_eq!(
            text.matches("Cannot reach the server").count(),
            1,
            "the down sentence reads once, in the title, got {text:?}"
        );
    }

    #[test]
    fn plain_choices_refuses_through_the_same_answer_guard() {
        // Ticket 1596: `--plain choices` prints through the one
        // guard the popup keys call (`app::refusal_for` over
        // `popup::answer_guard`), so the two can never disagree. A
        // live read prints the choices (exit 0); a saved copy, a
        // dead server and a stale read print the refusal sentence
        // with exit 1, never a silent no-op.
        use korapy_tui::model::{DecisionOption, NeedsYou, NeedsYouItem, Section};
        use korapy_tui::popup::ANSWER_STALE_AFTER_S;
        let decided = || {
            let mut app = App::default();
            app.snapshot = Some(korapy_tui::model::Snapshot {
                needs_you: Some(Section::Data(NeedsYou {
                    items: vec![NeedsYouItem {
                        kind: Some("decision".to_string()),
                        ref_: Some("repo-a#38".to_string()),
                        title: Some("Pick one".to_string()),
                        project: Some("proj-a".to_string()),
                        options: vec![DecisionOption {
                            number: Some(1),
                            text: Some("ship it".to_string()),
                            recommended: Some(true),
                        }],
                        ..Default::default()
                    }],
                    ..Default::default()
                })),
                ..Default::default()
            });
            app
        };
        let choices = || PlainView::Choices("repo-a#38".to_string());
        // A live read prints the choices.
        let mut live = decided();
        live.footer = Some(Footer::Ok {
            age_s: 3,
            read_s: None,
        });
        assert!(app::refusal_for(&live).is_none());
        let (text, code) = plain_result(&live, false, choices());
        assert_eq!(code, 0);
        assert!(
            text.contains("Decision repo-a#38"),
            "a live read prints the choices, got {text:?}"
        );
        // A saved copy, a dead server and a stale read refuse with
        // the guard's own sentence and exit 1.
        for (saved, footer, why) in [
            (
                true,
                Footer::Ok {
                    age_s: 240,
                    read_s: None,
                },
                "saved copy",
            ),
            (
                false,
                Footer::Down {
                    age_s: 60,
                    addr: None,
                },
                "server down",
            ),
            (
                false,
                Footer::Ok {
                    age_s: ANSWER_STALE_AFTER_S + 1,
                    read_s: None,
                },
                "refetch first",
            ),
        ] {
            let mut app = decided();
            app.is_saved = saved;
            app.footer = Some(footer);
            let sentence = app::refusal_for(&app)
                .map(|(_, sentence)| sentence)
                .expect("the guard refuses this screen");
            assert!(
                sentence.contains(why),
                "the guard names {why:?}, got {sentence:?}"
            );
            assert_eq!(
                plain_result(&app, false, choices()),
                (sentence, 1),
                "the plain path prints the guard's sentence with exit 1"
            );
        }
    }

    fn app_with_stale_read() -> App {
        use korapy_tui::model::{FleetHeader, Snapshot};
        let mut app = App::default();
        app.snapshot = Some(Snapshot {
            fleet_header: Some(FleetHeader {
                now: Some(1000.0),
                now_iso: Some("2026-11-07T19:42:16.000000-03:00".to_string()),
                host: Some("host-1".to_string()),
                ..Default::default()
            }),
            ..Default::default()
        });
        app.footer = Some(Footer::Ok {
            age_s: 40,
            read_s: None,
        });
        app
    }

    fn backoff_at(now: Instant, poll_s: u64) -> VersionBackoff {
        VersionBackoff {
            next: now,
            interval_s: poll_s,
            last: None,
        }
    }

    fn ok_answer() -> Result<VersionDoc, ClientError> {
        Ok(VersionDoc {
            api: 1,
            schema_version: 11,
        })
    }

    #[test]
    fn refused_version_polls_ride_the_poll_cadence() {
        // The refused worker wakes every debounce slice (and early on
        // a selection change): the version re-check must go out once
        // per poll interval, not once per wake. The timer advances
        // only when the answer folds, so repeated checks inside the
        // interval stay quiet with no extra GET.
        let poll_s = 5;
        let first = Instant::now();
        let mut state = backoff_at(first, poll_s);
        assert!(
            version_backoff_due(&mut state, first),
            "the first refused tick polls at once"
        );
        // The worker fetches once, then folds the answer: the timer
        // advances only on the fold, so every later wake inside the
        // interval stays quiet with no extra GET.
        let done = first + Duration::from_millis(20);
        let seen = version_fingerprint(&ok_answer());
        note_version_seen(&mut state, done, &seen, poll_s);
        assert!(
            !version_backoff_due(&mut state, done),
            "the fold re-arms the timer"
        );
        assert!(
            !version_backoff_due(&mut state, done + korapy_tui::peek::DEBOUNCE),
            "a debounce tick later stays quiet"
        );
        assert!(
            !version_backoff_due(
                &mut state,
                done + Duration::from_secs(poll_s) - Duration::from_millis(1)
            ),
            "no re-check inside the interval"
        );
        assert!(version_backoff_due(
            &mut state,
            done + Duration::from_secs(poll_s) + Duration::from_millis(1)
        ));
    }

    #[test]
    fn an_unchanged_version_answer_backs_off_to_one_per_minute() {
        // A refused server whose answer never changes decays: 5 s,
        // 10 s, 20 s, 40 s, then the 60 s cap holds.
        let poll_s = 5;
        let first = Instant::now();
        let mut state = backoff_at(first, poll_s);
        let seen = version_fingerprint(&ok_answer());
        // The first refused tick polls at once and folds the poll
        // interval; every unchanged answer after doubles it.
        let mut done = first;
        assert!(version_backoff_due(&mut state, done));
        note_version_seen(&mut state, done, &seen, poll_s);
        assert_eq!(state.interval_s, poll_s);
        for next_interval in [10, 20, 40, 60, 60] {
            let wait = state.interval_s;
            assert!(
                !version_backoff_due(
                    &mut state,
                    done + Duration::from_secs(wait) - Duration::from_millis(1)
                ),
                "quiet inside the {wait} s step"
            );
            done += Duration::from_secs(wait);
            assert!(
                version_backoff_due(&mut state, done),
                "due at the backed-off deadline"
            );
            note_version_seen(&mut state, done, &seen, poll_s);
            assert_eq!(state.interval_s, next_interval);
        }
        assert_eq!(state.interval_s, VERSION_BACKOFF_MAX_S);
        assert_eq!(
            state.next,
            done + Duration::from_secs(VERSION_BACKOFF_MAX_S)
        );
    }

    #[test]
    fn a_changed_version_answer_resets_the_backoff() {
        // The server moves mid-refusal (a rolling upgrade answers a
        // new pair): the interval resets to the poll interval instead
        // of holding the backed-off minute.
        let poll_s = 5;
        let first = Instant::now();
        let mut state = backoff_at(first, poll_s);
        let old = version_fingerprint(&ok_answer());
        note_version_seen(&mut state, first, &old, poll_s);
        let backed = first + Duration::from_secs(poll_s);
        note_version_seen(&mut state, backed, &old, poll_s);
        assert_eq!(state.interval_s, 10);
        let moved = version_fingerprint(&Ok(VersionDoc {
            api: 1,
            schema_version: 12,
        }));
        let done = backed + Duration::from_secs(10);
        note_version_seen(&mut state, done, &moved, poll_s);
        assert_eq!(state.interval_s, poll_s, "a changed answer resets");
        assert_eq!(state.next, done + Duration::from_secs(poll_s));
        // A repeated failure keeps its own lane too: identical errors
        // back off together, and a new failure kind resets.
        let down = version_fingerprint(&Err(ClientError::Down("reset".to_string())));
        note_version_seen(&mut state, done, &down, poll_s);
        assert_eq!(state.interval_s, poll_s);
        note_version_seen(
            &mut state,
            done + Duration::from_secs(poll_s),
            &down,
            poll_s,
        );
        assert_eq!(state.interval_s, 10, "the same failure backs off");
    }

    #[test]
    fn manual_refetch_makes_the_next_snapshot_poll_due_at_once() {
        // `r` emits `Effect::FetchSnapshot`; the worker must treat
        // that wake as due at once, while any other wake stays on
        // the regular cadence. Pure: a forced poll is due even when
        // the deadline lies ahead.
        let now = Instant::now();
        let due = now + Duration::from_secs(60);
        assert!(
            !snapshot_poll_due(due, now, false),
            "a plain wake never polls early"
        );
        assert!(
            snapshot_poll_due(due, now, true),
            "`r` makes the next poll due at once"
        );
        assert!(snapshot_poll_due(now, now, false));
    }

    #[test]
    fn a_manual_refetch_polls_the_snapshot_within_one_second() {
        // The ticket's failing scenario: with a long poll interval
        // the worker sends no snapshot GET until `r` parks a
        // refetch; after it, one snapshot GET reaches the stub
        // within one second.
        use std::sync::Mutex as StdMutex;
        let seen: Arc<StdMutex<Vec<std::time::Instant>>> = Arc::new(StdMutex::new(Vec::new()));
        let seen_server = Arc::clone(&seen);
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let server = thread::spawn(move || {
            // Exactly one snapshot GET is due on this pass: the
            // forced refetch. A second accept would block forever,
            // hanging the suite on the join below.
            for _ in 0..1 {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                if first.starts_with("GET /v1/snapshot ") {
                    seen_server.lock().unwrap().push(std::time::Instant::now());
                }
                let body = "{\"schema_version\":11}";
                let reply = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                if stream.write_all(reply.as_bytes()).is_err() {
                    return;
                }
            }
        });
        let client = Client::loopback(&addr).expect("loopback client");
        let (tx, rx) = mpsc::channel();
        let (wake_tx, wake_rx) = mpsc::channel();
        let refetch = Arc::new(AtomicBool::new(false));
        let _worker = spawn_fetcher(
            tx,
            client,
            60,
            Arc::new(Mutex::new(None)),
            Arc::new(AtomicBool::new(false)),
            FetchInputs {
                slot: Arc::new(Mutex::new(None)),
                refresh: Arc::new(Mutex::new(None)),
                wake: wake_rx,
                refetch: Arc::clone(&refetch),
                timeline_refresh: Arc::new(Mutex::new(None)),
            },
        );
        // The long interval sends nothing on its own: the debounce
        // wakes fire, but the snapshot deadline lies ahead.
        thread::sleep(Duration::from_millis(350));
        assert!(
            seen.lock().unwrap().is_empty(),
            "no snapshot GET before `r` on a long interval"
        );
        let pressed = std::time::Instant::now();
        refetch.store(true, Ordering::SeqCst);
        let _ = wake_tx.send(());
        let event = rx
            .recv_timeout(Duration::from_secs(1))
            .expect("the forced poll answers within one second");
        assert!(
            matches!(event, Event::Fetched(_)),
            "the forced poll is a snapshot fetch, got {event:?}"
        );
        let gets = seen.lock().unwrap();
        assert_eq!(gets.len(), 1, "one snapshot GET reaches the stub");
        assert!(
            gets[0].duration_since(pressed) < Duration::from_secs(1),
            "`r` reaches the stub within one second"
        );
        drop(wake_tx);
        let _ = server.join();
    }

    #[test]
    fn a_manual_refetch_forces_a_version_poll_while_refused() {
        // While an API refusal holds the worker polls the version
        // route only: `r` bypasses the version backoff and re-checks
        // at once instead of polling the snapshot.
        use std::sync::Mutex as StdMutex;
        let versions: Arc<StdMutex<Vec<std::time::Instant>>> = Arc::new(StdMutex::new(Vec::new()));
        let snapshots: Arc<StdMutex<Vec<std::time::Instant>>> = Arc::new(StdMutex::new(Vec::new()));
        let seen_versions = Arc::clone(&versions);
        let seen_snapshots = Arc::clone(&snapshots);
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let addr = listener.local_addr().unwrap().to_string();
        let server = thread::spawn(move || {
            // One immediate version re-check plus the forced one;
            // no snapshot GET is ever due while refused.
            for _ in 0..2 {
                let Ok((mut stream, _)) = listener.accept() else {
                    return;
                };
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut first = String::new();
                if reader.read_line(&mut first).unwrap_or(0) == 0 {
                    return;
                }
                let mut line = String::new();
                loop {
                    line.clear();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    if line.trim_end().is_empty() {
                        break;
                    }
                }
                let body = if first.starts_with("GET /v1/version ") {
                    seen_versions
                        .lock()
                        .unwrap()
                        .push(std::time::Instant::now());
                    "{\"api\":1,\"schema_version\":11}".to_string()
                } else {
                    seen_snapshots
                        .lock()
                        .unwrap()
                        .push(std::time::Instant::now());
                    "{\"schema_version\":11}".to_string()
                };
                let reply = format!(
                    "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                if stream.write_all(reply.as_bytes()).is_err() {
                    return;
                }
            }
        });
        let client = Client::loopback(&addr).expect("loopback client");
        let (tx, rx) = mpsc::channel();
        let (wake_tx, wake_rx) = mpsc::channel();
        let refetch = Arc::new(AtomicBool::new(false));
        let _worker = spawn_fetcher(
            tx,
            client,
            60,
            Arc::new(Mutex::new(None)),
            Arc::new(AtomicBool::new(true)),
            FetchInputs {
                slot: Arc::new(Mutex::new(None)),
                refresh: Arc::new(Mutex::new(None)),
                wake: wake_rx,
                refetch: Arc::clone(&refetch),
                timeline_refresh: Arc::new(Mutex::new(None)),
            },
        );
        // The refused worker re-checks at once on its first pass,
        // then backs off: the debounce wakes after it stay quiet
        // with no extra version GET.
        let first = rx
            .recv_timeout(Duration::from_secs(1))
            .expect("the first refused re-check answers");
        assert!(matches!(first, Event::Version { .. }));
        thread::sleep(Duration::from_millis(350));
        assert_eq!(versions.lock().unwrap().len(), 1);
        let pressed = std::time::Instant::now();
        refetch.store(true, Ordering::SeqCst);
        let _ = wake_tx.send(());
        let event = rx
            .recv_timeout(Duration::from_secs(1))
            .expect("the forced re-check answers within one second");
        assert!(
            matches!(event, Event::Version { .. }),
            "the forced poll is a version re-check, got {event:?}"
        );
        assert_eq!(versions.lock().unwrap().len(), 2);
        let checked = versions.lock().unwrap();
        assert!(
            checked[1].duration_since(pressed) < Duration::from_secs(1),
            "`r` re-checks within one second while refused"
        );
        drop(checked);
        assert!(
            snapshots.lock().unwrap().is_empty(),
            "no snapshot GET while refused, even on `r`"
        );
        drop(wake_tx);
        let _ = server.join();
    }

    #[test]
    fn no_version_recheck_while_the_interval_holds() {
        // The backoff takes no selection and no ask: a whole interval
        // of debounce-slice wakes stays quiet, so an unchanged
        // selection costs zero version GETs between re-checks.
        let poll_s = 5;
        let first = Instant::now();
        let mut state = backoff_at(first, poll_s);
        note_version_seen(
            &mut state,
            first,
            &version_fingerprint(&ok_answer()),
            poll_s,
        );
        let mut tick = first;
        let end = first + Duration::from_secs(poll_s);
        while tick < end {
            assert!(!version_backoff_due(&mut state, tick), "quiet at {tick:?}");
            tick += korapy_tui::peek::DEBOUNCE;
        }
    }
}
