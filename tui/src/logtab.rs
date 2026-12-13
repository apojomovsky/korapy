//! The Log tab ladder: one ticket's progress as clear steps.
//!
//! Ticket 1568, step 1 (the TUI half): the ladder derives only from
//! the snapshot (the ticket row plus the agent rows), so every time
//! the snapshot cannot give reads `?`. When the timeline endpoint
//! answers, the same ladder maps from its steps and events instead,
//! with the recent-events list below. No state is ever carried by
//! colour alone: every state pairs its glyph with its word, and the
//! banned screen words (the claim word included, so the taken step
//! reads `taken by a worker`) never reach a line.

use crate::model::Snapshot;

/// One step state: the timeline's eight words, each with its glyph,
/// its ASCII mirror and its tone.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StepState {
    Done,
    Now,
    Waiting,
    Failed,
    Skipped,
    Na,
    Unknown,
    Next,
}

impl StepState {
    /// The server word for this state.
    pub fn word(self) -> &'static str {
        match self {
            StepState::Done => "done",
            StepState::Now => "now",
            StepState::Waiting => "waiting",
            StepState::Failed => "failed",
            StepState::Skipped => "skipped",
            StepState::Na => "n/a",
            StepState::Unknown => "unknown",
            StepState::Next => "next",
        }
    }

    /// The unicode glyph for this state.
    pub fn glyph(self) -> char {
        match self {
            StepState::Done => '✓',
            StepState::Now => '●',
            StepState::Waiting => '▲',
            StepState::Failed => '✕',
            StepState::Skipped => '–',
            StepState::Na => '·',
            StepState::Unknown => '?',
            StepState::Next => '○',
        }
    }

    /// The ASCII mirror for this state (`--ascii`).
    pub fn ascii(self) -> char {
        match self {
            StepState::Done => 'v',
            StepState::Now => '>',
            StepState::Waiting => '^',
            StepState::Failed => 'x',
            StepState::Skipped => '-',
            StepState::Na => '.',
            StepState::Unknown => '?',
            StepState::Next => 'o',
        }
    }

    /// The tone for this state: ok for done, accent bold for now,
    /// warn for waiting, err for failed, idle for skipped and next,
    /// text-3 (faint) for n/a and unknown.
    pub fn tone(self) -> crate::theme::Tone {
        use crate::theme::Tone;
        match self {
            StepState::Done => Tone::Ok,
            StepState::Now => Tone::Accent,
            StepState::Waiting => Tone::Warn,
            StepState::Failed => Tone::Err,
            StepState::Skipped => Tone::Idle,
            StepState::Na => Tone::Faint,
            StepState::Unknown => Tone::Faint,
            StepState::Next => Tone::Idle,
        }
    }

    /// Whether the now step reads bold in its tone.
    pub fn bold(self) -> bool {
        self == StepState::Now
    }

    /// Parse a server state word; anything else reads unknown, never
    /// invented.
    pub fn parse(word: &str) -> StepState {
        match word {
            "done" => StepState::Done,
            "now" => StepState::Now,
            "waiting" => StepState::Waiting,
            "failed" => StepState::Failed,
            "skipped" => StepState::Skipped,
            "na" => StepState::Na,
            "unknown" => StepState::Unknown,
            "next" => StepState::Next,
            _ => StepState::Unknown,
        }
    }
}

/// One state cell: glyph plus word, never the glyph alone.
pub fn state_cell(state: StepState, ascii: bool) -> String {
    let mark = if ascii { state.ascii() } else { state.glyph() };
    format!("{mark} {}", state.word())
}

/// The display name for a step id.
pub fn step_name(id: &str) -> &'static str {
    match id {
        "filed" => "Filed",
        "ready" => "Ready",
        "taken" => "Taken by a worker",
        "worker" => "Worker running",
        "pull" => "Pull request",
        "review" => "Code review",
        "fixes" => "Fix rounds",
        "ui_review" => "UI review",
        "checks" => "Checks green",
        "approved" => "Approved",
        "merged" => "Merged",
        "closed" => "Closed",
        _ => "Unknown step",
    }
}

/// One agent row as the ladder reads it.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AgentFact {
    pub role: String,
    pub started_at: Option<f64>,
    pub status: String,
    pub activity: String,
    pub started_by: String,
}

/// One ticket as the ladder reads it: the ticket row plus its hold
/// and agent rows. UI review stays hidden: the snapshot names no
/// project requirement for it, so step 1 can never show it.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct TicketFacts {
    pub title: String,
    pub project: String,
    pub repo: String,
    pub number: u64,
    pub stage: String,
    pub round: u64,
    pub round_known: bool,
    pub pull: Option<u64>,
    pub since: Option<f64>,
    pub wait: String,
    pub blocked_by: Vec<u64>,
    pub hold_reason: String,
    pub tz_offset_s: Option<i64>,
    pub agents: Vec<AgentFact>,
}

/// One ladder row: the display strings are computed at build time
/// from the snapshot's own clock, so a down server freezes them.
#[derive(Debug, Clone, PartialEq)]
pub struct Step {
    /// The server step id (`filed`, `ready`, ...).
    pub id: &'static str,
    /// The display name (`Taken by a worker`, ...).
    pub name: &'static str,
    pub state: StepState,
    /// The clock text (`~19:40:00`) or `?`.
    pub when: String,
    /// The duration text (`41m`) or `?`.
    pub for_dur: String,
    pub detail: String,
    /// The `fix rounds` sub-rows (`round N of M ...`); only the
    /// timeline names per-round rows, so step 1 leaves this empty.
    pub sub: Vec<Step>,
}

impl Step {
    /// The WHEN column text.
    pub fn when_text(&self) -> &str {
        &self.when
    }

    /// The FOR column text.
    pub fn for_text(&self) -> &str {
        &self.for_dur
    }
}

/// The clock text for an epoch: `HH:MM:SS` in the snapshot's offset
/// (UTC when none reads), `?` with no stamp. Snapshot times are
/// poll-time readings, so step 1 marks every time approximate.
pub fn clock_text(at: Option<f64>, tz_offset_s: Option<i64>) -> String {
    let Some(at) = at else {
        return "?".to_string();
    };
    if !at.is_finite() {
        return "?".to_string();
    }
    let shifted = at as i64 + tz_offset_s.unwrap_or(0);
    let day = shifted.rem_euclid(86_400);
    format!("{:02}:{:02}:{:02}", day / 3600, (day % 3600) / 60, day % 60)
}

/// The timeline fetch target: one ticket's repo and number.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TimelineTarget {
    pub repo: String,
    pub number: u64,
}

/// Reword the server's claim vocabulary for the screen: the Log
/// tab says `taken by a worker`, never the claim word. Covers every
/// phrasing `timeline.build_timeline` emits today (`claimed by X`,
/// `claimed`, `not claimed yet`, `claim released`, `gave up, claim
/// released`); anything else falls back to a closed rewording, so a
/// future server phrasing still loses the claim word instead of
/// reaching the screen.
pub fn reword_claimed(text: &str) -> String {
    if text == "claimed" {
        return "taken by a worker".to_string();
    }
    if text == "not claimed yet" {
        return "no worker yet".to_string();
    }
    if let Some(rest) = text.strip_prefix("claimed by ") {
        return format!("taken by {rest}");
    }
    let out = text
        .replace("gave up, claim released", "gave up, worker released")
        .replace("claim released", "worker released");
    let out = replace_ci(&out, "claimed", "taken");
    replace_ci(&out, "claim", "take")
}

/// Replace an ASCII needle case-insensitively with a fixed
/// replacement, so a residual server phrasing (`claim pending`,
/// `re-claimed`, capitalised `Claimed`) still loses the claim word
/// instead of passing through to the screen.
fn replace_ci(haystack: &str, needle: &str, replacement: &str) -> String {
    let hay = haystack.as_bytes();
    let want = needle.as_bytes();
    let mut out = String::with_capacity(haystack.len());
    let mut i = 0;
    while i + want.len() <= hay.len() {
        let hits = hay[i..i + want.len()]
            .iter()
            .zip(want.iter())
            .all(|(a, b)| a.to_ascii_lowercase() == *b);
        if hits {
            out.push_str(replacement);
            i += want.len();
        } else {
            let next = haystack[i..].chars().next().expect("char boundary holds");
            out.push(next);
            i += next.len_utf8();
        }
    }
    out.push_str(&haystack[i..]);
    out
}

/// Parse a `repo#number` reference; anything else reads `None`.
/// Split in `words::ticket_parts` (the one place splitting ticket
/// refs), with the popup and `--plain log` entry policy on top: the
/// repo names no whitespace and carries no extra `#`, and the number
/// is never zero.
pub fn parse_ref(text: &str) -> Option<(String, u64)> {
    let (repo, number) = crate::words::ticket_parts(text)?;
    if repo.is_empty() || repo.contains(char::is_whitespace) || repo.contains('#') {
        return None;
    }
    if number == 0 {
        return None;
    }
    Some((repo.to_string(), number))
}

fn str_field(value: &serde_json::Value, name: &str) -> String {
    value
        .get(name)
        .and_then(|field| field.as_str())
        .unwrap_or("")
        .to_string()
}

fn opt_u64(value: &serde_json::Value, name: &str) -> Option<u64> {
    value.get(name).and_then(|field| {
        if field.is_null() {
            None
        } else {
            field.as_u64()
        }
    })
}

fn opt_f64(value: &serde_json::Value, name: &str) -> Option<f64> {
    value.get(name).and_then(|field| {
        if field.is_null() {
            None
        } else {
            field.as_f64()
        }
    })
}

/// Whether an agent row belongs to a ticket: the ticket number
/// (checked at the call site) plus the full repo spelling on both
/// sides, or the project both sides name. Agent rows file under a
/// short or aliased repo spelling on live data, so the bare repo
/// name alone never joins (`a/x` and `b/x` share `x` but name
/// different tickets); the project both sides carry is the alias
/// map, like the server's spelling union. The ticket lookup stays
/// exact; only the agent join reads the project.
pub fn same_ticket_repo(
    left_repo: &str,
    left_project: &str,
    right_repo: &str,
    right_project: &str,
) -> bool {
    if !left_repo.is_empty() && left_repo == right_repo {
        return true;
    }
    !left_project.is_empty() && left_project == right_project
}

/// The snapshot ticket repo for an agent row: the row's own repo
/// when the ticket files under it, else the ticket filing the same
/// number under the row's project (agent rows carry a short or
/// aliased repo spelling while the ticket files the full one, so
/// the popup and its fetch read the full spelling). `None` when
/// the snapshot names no such ticket.
pub fn ticket_repo_for_agent(
    snapshot: &Snapshot,
    agent_repo: &str,
    agent_project: &str,
    number: u64,
) -> Option<String> {
    let tickets = match snapshot.tickets.as_ref()? {
        crate::model::Section::Data(value) => value.as_array()?.clone(),
        crate::model::Section::Error { .. } => return None,
    };
    let row = tickets.iter().find(|ticket| {
        ticket.get("number").and_then(|value| value.as_u64()) == Some(number)
            && same_ticket_repo(
                agent_repo,
                agent_project,
                ticket
                    .get("repo")
                    .and_then(|value| value.as_str())
                    .unwrap_or(""),
                ticket
                    .get("project")
                    .and_then(|value| value.as_str())
                    .unwrap_or(""),
            )
    })?;
    row.get("repo")
        .and_then(|value| value.as_str())
        .map(|repo| repo.to_string())
}

/// The ticket facts for the Log tab: the snapshot row when it names
/// the ticket, else the timeline-only facts when the timeline
/// answered (project, round and pull read `?`). `None` when neither
/// source names the ticket, so the tab reads `no log yet`. The one
/// place the timeline-only fallback lives: the popup and `--plain
/// log` both read through here and can never disagree.
pub fn facts_for_log(
    snapshot: &Snapshot,
    repo: &str,
    number: u64,
    timeline: Option<&crate::model::TimelineDoc>,
) -> Option<TicketFacts> {
    if let Some(facts) = facts_from_snapshot(snapshot, repo, number) {
        return Some(facts);
    }
    let doc = timeline?;
    Some(TicketFacts {
        title: doc.title.clone(),
        project: "?".to_string(),
        repo: repo.to_string(),
        number,
        tz_offset_s: snapshot
            .fleet_header
            .as_ref()
            .and_then(|header| header.tz_offset_s),
        ..Default::default()
    })
}

/// The ticket facts for one `repo#number` from the snapshot: the
/// ticket row, its hold row and its agent rows. `None` when the
/// snapshot names no such ticket.
pub fn facts_from_snapshot(snapshot: &Snapshot, repo: &str, number: u64) -> Option<TicketFacts> {
    let tickets = match snapshot.tickets.as_ref()? {
        crate::model::Section::Data(value) => value.as_array()?.clone(),
        crate::model::Section::Error { .. } => return None,
    };
    let row = tickets.iter().find(|ticket| {
        ticket.get("repo").and_then(|value| value.as_str()) == Some(repo)
            && ticket.get("number").and_then(|value| value.as_u64()) == Some(number)
    })?;
    let wanted = format!("{repo}#{number}");
    let hold_reason = snapshot
        .holds
        .as_ref()
        .and_then(|holds| {
            holds.held_rows().iter().find(|held| {
                held.get("ref").and_then(|value| value.as_str()) == Some(wanted.as_str())
            })
        })
        .map(|held| {
            let reason = str_field(held, "reason");
            if reason.is_empty() {
                "held".to_string()
            } else {
                reason
            }
        })
        .unwrap_or_default();
    let ticket_project = str_field(row, "project");
    let agents = match snapshot.agents.as_ref() {
        Some(crate::model::Section::Data(rows)) => rows
            .iter()
            .filter(|row| {
                row.number == Some(number)
                    && same_ticket_repo(
                        row.repo.as_deref().unwrap_or(""),
                        row.project.as_deref().unwrap_or(""),
                        repo,
                        &ticket_project,
                    )
            })
            .map(|row| AgentFact {
                role: row.role.clone().unwrap_or_default(),
                started_at: row.started_at,
                status: row.status.clone().unwrap_or_default(),
                activity: row.activity.clone().unwrap_or_default(),
                started_by: row.started_by.clone().unwrap_or_default(),
            })
            .collect(),
        _ => Vec::new(),
    };
    let round = row.get("round").and_then(|value| value.as_u64());
    Some(TicketFacts {
        title: str_field(row, "title"),
        project: str_field(row, "project"),
        repo: repo.to_string(),
        number,
        stage: str_field(row, "stage"),
        round: round.unwrap_or(0),
        round_known: round.is_some(),
        pull: opt_u64(row, "pull"),
        since: opt_f64(row, "since"),
        wait: str_field(row, "wait"),
        blocked_by: row
            .get("blocked_by")
            .and_then(|value| value.as_array())
            .map(|items| items.iter().filter_map(|item| item.as_u64()).collect())
            .unwrap_or_default(),
        hold_reason,
        tz_offset_s: snapshot
            .fleet_header
            .as_ref()
            .and_then(|header| header.tz_offset_s),
        agents,
    })
}

fn worker_of(facts: &TicketFacts) -> Option<&AgentFact> {
    facts
        .agents
        .iter()
        .filter(|agent| agent.role == "worker")
        .max_by(|left, right| {
            left.started_at
                .unwrap_or(f64::NEG_INFINITY)
                .total_cmp(&right.started_at.unwrap_or(f64::NEG_INFINITY))
        })
}

/// The ladder from snapshot facts (step 1). Every gap reads
/// `unknown` with `?`: the snapshot never names review rounds,
/// check results, approvals, merges or closes.
pub fn ladder_from_facts(facts: &TicketFacts, now: f64) -> Vec<Step> {
    let tz = facts.tz_offset_s;
    let when_of = |at: Option<f64>| match at {
        Some(_) => format!("~{}", clock_text(at, tz)),
        None => "?".to_string(),
    };
    let for_open = |at: Option<f64>| match at {
        Some(_) => crate::agents_view::format_running(at, Some(now)),
        None => "?".to_string(),
    };
    let worker = worker_of(facts);
    // A live worker row proves the ticket is past the queue even
    // when the snapshot stage still reads queued or blocked (the
    // stage lags the row on live data): earlier steps read done,
    // never next. Past the queue the stage rules again, so an
    // in-review ticket keeps review current.
    let worker_live = matches!(
        worker.map(|agent| agent.status.as_str()),
        Some("running" | "quiet")
    ) && matches!(facts.stage.as_str(), "queued" | "blocked");
    let past_queue = !matches!(facts.stage.as_str(), "queued" | "blocked" | "") || worker_live;
    let queued = matches!(facts.stage.as_str(), "queued" | "blocked");
    let working = facts.stage == "working";
    let has_pull = facts.pull.is_some();
    let past_review = matches!(facts.stage.as_str(), "fixing" | "shipping" | "merged");
    let in_review = facts.stage == "in review";
    let fixing = facts.stage == "fixing";
    let shipping = facts.stage == "shipping";
    let done_stage = facts.stage == "merged";

    let mut steps = Vec::new();
    // Filed: the snapshot never names the filed time (`since` is
    // when the ticket entered its current stage), so step 1 always
    // reads unknown here; the timeline names the real filed time.
    steps.push(Step {
        id: "filed",
        name: step_name("filed"),
        state: StepState::Unknown,
        when: "?".to_string(),
        for_dur: "?".to_string(),
        detail: "filed time not recorded".to_string(),
        sub: Vec::new(),
    });
    // Ready: the wait, the hold or the blockers behind the stall.
    // Server-sent wait words, cleaned and reworded: the wait or
    // hold text can carry the claim word (`already claimed by ...,
    // start refused`), which never reaches the screen.
    let mut ready_reason = String::new();
    if !facts.wait.is_empty() {
        ready_reason = reword_claimed(&crate::render::clean(&facts.wait));
    } else if !facts.hold_reason.is_empty() {
        ready_reason = format!(
            "held: {}",
            reword_claimed(&crate::render::clean(&facts.hold_reason))
        );
    } else if !facts.blocked_by.is_empty() {
        let blockers: Vec<String> = facts
            .blocked_by
            .iter()
            .map(|number| format!("#{number}"))
            .collect();
        ready_reason = format!("blocked by {}", blockers.join(", "));
    }
    // Ready: the stall reads on this step with its reason while the
    // ticket queues; past the queue the wait is history. Times read
    // `?`: `since` names the current stage's entry, never the ready
    // time.
    if queued && !worker_live {
        let detail = if ready_reason.is_empty() {
            "waiting".to_string()
        } else {
            format!("waiting: {ready_reason}")
        };
        steps.push(Step {
            id: "ready",
            name: step_name("ready"),
            state: StepState::Waiting,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail,
            sub: Vec::new(),
        });
    } else if past_queue {
        steps.push(Step {
            id: "ready",
            name: step_name("ready"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: if ready_reason.is_empty() {
                "no wait".to_string()
            } else {
                format!("wait: {ready_reason}")
            },
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "ready",
            name: step_name("ready"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "not seen yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Taken by a worker: done once a worker row started. The started
    // word names the starter the server sent (`started by <who>`);
    // the claim word never reaches the screen.
    match worker.and_then(|agent| agent.started_at) {
        Some(_) => {
            let starter = worker
                .map(|agent| agent.started_by.clone())
                .unwrap_or_default();
            // The step name already says a worker took it; the
            // detail names the starter or stays empty, never
            // repeating the name.
            let detail = if starter.is_empty() {
                "·".to_string()
            } else {
                format!("started by {starter}")
            };
            steps.push(Step {
                id: "taken",
                name: step_name("taken"),
                state: StepState::Done,
                when: when_of(worker.and_then(|agent| agent.started_at)),
                for_dur: for_open(worker.and_then(|agent| agent.started_at)),
                detail,
                sub: Vec::new(),
            });
        }
        // The stage proves the take past the queue even when the
        // worker row is gone; while queued the take is plain future
        // (next), never the waiting step. The step name already
        // says a worker took it, so the detail stays empty.
        None if past_queue => steps.push(Step {
            id: "taken",
            name: step_name("taken"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "·".to_string(),
            sub: Vec::new(),
        }),
        None if queued => steps.push(Step {
            id: "taken",
            name: step_name("taken"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no worker yet".to_string(),
            sub: Vec::new(),
        }),
        None => steps.push(Step {
            id: "taken",
            name: step_name("taken"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no worker yet".to_string(),
            sub: Vec::new(),
        }),
    }
    // Worker running: the live row's state and activity while the
    // ticket works; past that the work is history even when the row
    // reads failed or is gone. In the queue the row is newer than
    // the stage on live data, so a live row is current there too.
    match worker {
        Some(agent) if working || worker_live => {
            let by = if agent.started_by.is_empty() {
                String::new()
            } else {
                format!(", started by {}", agent.started_by)
            };
            let doing = crate::render::clean(&agent.activity);
            let doing = if doing.is_empty() {
                "·".to_string()
            } else {
                doing
            };
            match agent.status.as_str() {
                "running" | "quiet" => steps.push(Step {
                    id: "worker",
                    name: step_name("worker"),
                    state: StepState::Now,
                    when: when_of(agent.started_at),
                    for_dur: for_open(agent.started_at),
                    detail: format!("{doing}{by}"),
                    sub: Vec::new(),
                }),
                "failed" | "lost" => steps.push(Step {
                    id: "worker",
                    name: step_name("worker"),
                    state: StepState::Failed,
                    when: when_of(agent.started_at),
                    for_dur: "?".to_string(),
                    detail: format!("worker {} ({doing}){by}", agent.status),
                    sub: Vec::new(),
                }),
                _ => steps.push(Step {
                    id: "worker",
                    name: step_name("worker"),
                    state: StepState::Done,
                    when: when_of(agent.started_at),
                    for_dur: "?".to_string(),
                    detail: format!("worker {} ({doing}){by}", agent.status),
                    sub: Vec::new(),
                }),
            }
        }
        Some(agent) => {
            let by = if agent.started_by.is_empty() {
                String::new()
            } else {
                format!(", started by {}", agent.started_by)
            };
            let doing = crate::render::clean(&agent.activity);
            let doing = if doing.is_empty() {
                "·".to_string()
            } else {
                doing
            };
            steps.push(Step {
                id: "worker",
                name: step_name("worker"),
                state: StepState::Done,
                when: when_of(agent.started_at),
                for_dur: "?".to_string(),
                detail: format!("worker {} ({doing}){by}", agent.status),
                sub: Vec::new(),
            });
        }
        // The stage proves the work past the queue even when the
        // worker row is gone; while queued the run is plain future.
        // A working ticket with no joined row is unknown, never
        // done: no row joined, so nothing proves the run (agent
        // rows file under another repo spelling or alias on live
        // data, and a miss must read as a miss).
        None if working => steps.push(Step {
            id: "worker",
            name: step_name("worker"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "worker not seen".to_string(),
            sub: Vec::new(),
        }),
        None if past_queue => steps.push(Step {
            id: "worker",
            name: step_name("worker"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "worker finished".to_string(),
            sub: Vec::new(),
        }),
        None if queued => steps.push(Step {
            id: "worker",
            name: step_name("worker"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no worker yet".to_string(),
            sub: Vec::new(),
        }),
        None => steps.push(Step {
            id: "worker",
            name: step_name("worker"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no worker yet".to_string(),
            sub: Vec::new(),
        }),
    }
    // Pull request: done while a pull number reads. Times read
    // `?`: the snapshot carries no pull clock, only the number.
    match facts.pull {
        Some(number) => steps.push(Step {
            id: "pull",
            name: step_name("pull"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: if done_stage {
                format!("pull {number} merged")
            } else {
                format!("pull {number}")
            },
            sub: Vec::new(),
        }),
        // The stage proves the pull past review even when its
        // number never reached the snapshot; while working or queued
        // it is plain future, never the waiting step.
        None if done_stage => steps.push(Step {
            id: "pull",
            name: step_name("pull"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "merged".to_string(),
            sub: Vec::new(),
        }),
        None if past_review || in_review => steps.push(Step {
            id: "pull",
            name: step_name("pull"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "pull open".to_string(),
            sub: Vec::new(),
        }),
        None if working || queued => steps.push(Step {
            id: "pull",
            name: step_name("pull"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no pull yet".to_string(),
            sub: Vec::new(),
        }),
        None => steps.push(Step {
            id: "pull",
            name: step_name("pull"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no pull yet".to_string(),
            sub: Vec::new(),
        }),
    }
    // Code review: now while in review, done past it.
    if in_review {
        steps.push(Step {
            id: "review",
            name: step_name("review"),
            state: StepState::Now,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "waiting for review".to_string(),
            sub: Vec::new(),
        });
    } else if past_review || done_stage {
        steps.push(Step {
            id: "review",
            name: step_name("review"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "reviewed".to_string(),
            sub: Vec::new(),
        });
    } else if working && has_pull {
        steps.push(Step {
            id: "review",
            name: step_name("review"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "waiting for review".to_string(),
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "review",
            name: step_name("review"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no review yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Fix rounds: the round count the ticket row names; per-round
    // rows need the timeline, so step 1 names only the count. Past
    // rounds in review are history (done): the review itself is the
    // live step, never two nows at once.
    if fixing {
        steps.push(Step {
            id: "fixes",
            name: step_name("fixes"),
            state: StepState::Now,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: round_detail(facts),
            sub: Vec::new(),
        });
    } else if (in_review && facts.round_known && facts.round > 0) || past_review || done_stage {
        steps.push(Step {
            id: "fixes",
            name: step_name("fixes"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: round_detail(facts),
            sub: Vec::new(),
        });
    } else if in_review {
        steps.push(Step {
            id: "fixes",
            name: step_name("fixes"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no fix rounds yet".to_string(),
            sub: Vec::new(),
        });
    } else if has_pull {
        steps.push(Step {
            id: "fixes",
            name: step_name("fixes"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no review rounds yet".to_string(),
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "fixes",
            name: step_name("fixes"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no fix rounds yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Checks green: the snapshot never names the check rollup, so
    // step 1 never guesses it from the activity text; the timeline
    // names the real rollup.
    if done_stage || shipping {
        steps.push(Step {
            id: "checks",
            name: step_name("checks"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "passing".to_string(),
            sub: Vec::new(),
        });
    } else if has_pull {
        steps.push(Step {
            id: "checks",
            name: step_name("checks"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "not read yet".to_string(),
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "checks",
            name: step_name("checks"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no pull yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Approved: done past review; the approver needs the timeline.
    // Awaiting approval is plain future, never the waiting step.
    if done_stage || shipping {
        steps.push(Step {
            id: "approved",
            name: step_name("approved"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "approved".to_string(),
            sub: Vec::new(),
        });
    } else if has_pull {
        steps.push(Step {
            id: "approved",
            name: step_name("approved"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "not approved yet".to_string(),
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "approved",
            name: step_name("approved"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no pull yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Merged: done on the merged stage; shipping waits on the
    // merge itself, everything earlier plain future.
    if done_stage {
        let detail = match facts.pull {
            Some(number) => format!("pull {number} merged"),
            None => "merged".to_string(),
        };
        steps.push(Step {
            id: "merged",
            name: step_name("merged"),
            state: StepState::Done,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail,
            sub: Vec::new(),
        });
    } else if shipping {
        steps.push(Step {
            id: "merged",
            name: step_name("merged"),
            state: StepState::Waiting,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "not merged yet".to_string(),
            sub: Vec::new(),
        });
    } else if has_pull {
        steps.push(Step {
            id: "merged",
            name: step_name("merged"),
            state: StepState::Next,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "not merged yet".to_string(),
            sub: Vec::new(),
        });
    } else {
        steps.push(Step {
            id: "merged",
            name: step_name("merged"),
            state: StepState::Unknown,
            when: "?".to_string(),
            for_dur: "?".to_string(),
            detail: "no pull yet".to_string(),
            sub: Vec::new(),
        });
    }
    // Closed: the snapshot never names the close, so step 1 reads
    // unknown (a merged ticket still shows its merged step done).
    steps.push(Step {
        id: "closed",
        name: step_name("closed"),
        state: StepState::Unknown,
        when: "?".to_string(),
        for_dur: "?".to_string(),
        detail: "close not recorded".to_string(),
        sub: Vec::new(),
    });
    // Exactly one current step: the first live, failing, waiting or
    // upcoming row. Earlier rows are history (done or unknown); a
    // later live or waiting row drops to plain future (next), so
    // only the current row ever carries the accent or bold and the
    // blocked reason stays on the step that waits.
    let current = steps
        .iter()
        .position(|step| {
            matches!(
                step.state,
                StepState::Now | StepState::Failed | StepState::Waiting | StepState::Next
            )
        })
        .or_else(|| steps.iter().rposition(|step| step.state == StepState::Done));
    if let Some(at) = current {
        for (index, step) in steps.iter_mut().enumerate() {
            if index != at && matches!(step.state, StepState::Now | StepState::Waiting) {
                step.state = StepState::Next;
            }
        }
    }
    steps
}

fn round_detail(facts: &TicketFacts) -> String {
    if facts.round_known && facts.round > 0 {
        format!("round {}", facts.round)
    } else {
        "no fix rounds yet".to_string()
    }
}

/// The ladder from a timeline document: the server steps in order,
/// with the fix-round rows folded under their step and the UI
/// review step hidden unless the project requires it. Times render
/// in the snapshot's offset, like the step-1 ladder, so the two
/// sources never disagree on the clock.
///
/// `agents` are the snapshot's agent rows for the same ticket: the
/// server matches its agents under another repo spelling, so when
/// the timeline says `unknown` for the worker or review step the
/// snapshot rows fill it in (a running worker makes `Worker
/// running` current, a running reviewer makes `Code review`
/// current) instead of hiding a live row behind `?`.
pub fn ladder_from_timeline(
    doc: &crate::model::TimelineDoc,
    tz_offset_s: Option<i64>,
    agents: &[AgentFact],
) -> Vec<Step> {
    let mut steps: Vec<Step> = Vec::new();
    for row in &doc.steps {
        if row.step == "ui_review" && row.state == "na" {
            continue;
        }
        // Unknown ids join no fixed step: keep them out rather than
        // misfile them under a known one. A new server step needs
        // its own ladder row (and test), never a silent reuse.
        let id: Option<&'static str> = match row.step.as_str() {
            "filed" => Some("filed"),
            "ready" => Some("ready"),
            "taken" => Some("taken"),
            "worker" => Some("worker"),
            "pull" => Some("pull"),
            "review" => Some("review"),
            "fixes" => Some("fixes"),
            "ui_review" => Some("ui_review"),
            "checks" => Some("checks"),
            "approved" => Some("approved"),
            "merged" => Some("merged"),
            "closed" => Some("closed"),
            _ => None,
        };
        let Some(id) = id else {
            continue;
        };
        let name = step_name(&row.step);
        let step = Step {
            id,
            name,
            state: StepState::parse(&row.state),
            when: match row.at {
                Some(_) => {
                    let clock = clock_text(row.at, tz_offset_s);
                    if row.approx {
                        format!("~{clock}")
                    } else {
                        clock
                    }
                }
                None => "?".to_string(),
            },
            for_dur: match (row.at, row.until) {
                (Some(at), Some(until)) => {
                    crate::agents_view::format_running(Some(at), Some(until))
                }
                (Some(at), None) if row.state == "now" => {
                    crate::agents_view::format_running(Some(at), Some(doc.as_of))
                }
                _ => "?".to_string(),
            },
            detail: reword_claimed(&crate::render::clean(&row.detail)),
            sub: Vec::new(),
        };
        if row.step == "fixes" {
            if let Some(main) = steps.iter_mut().find(|step| step.id == "fixes") {
                main.sub.push(step);
                continue;
            }
        }
        steps.push(step);
    }
    fill_unknown_from_agents(&mut steps, agents, doc.as_of, tz_offset_s);
    normalise_timeline(&mut steps);
    steps
}

/// The latest snapshot agent row in a role, like the step-1
/// worker pick: the newest start wins.
fn latest_agent_role<'a>(agents: &'a [AgentFact], role: &str) -> Option<&'a AgentFact> {
    agents
        .iter()
        .filter(|agent| agent.role == role)
        .max_by(|left, right| {
            left.started_at
                .unwrap_or(f64::NEG_INFINITY)
                .total_cmp(&right.started_at.unwrap_or(f64::NEG_INFINITY))
        })
}

/// The snapshot fill for one `unknown` timeline step from one
/// agent row: a live row reads now, a failed or lost one failed,
/// any other ended one done. The wording mirrors the step-1
/// ladder, so the two sources never disagree on the words.
fn agent_fill(
    agent: &AgentFact,
    role_word: &str,
    as_of: f64,
    tz_offset_s: Option<i64>,
) -> (StepState, String, String, String) {
    let doing = crate::render::clean(&agent.activity);
    let doing = if doing.is_empty() {
        "·".to_string()
    } else {
        doing
    };
    let by = if agent.started_by.is_empty() {
        String::new()
    } else {
        format!(", started by {}", agent.started_by)
    };
    let when = match agent.started_at {
        Some(_) => format!("~{}", clock_text(agent.started_at, tz_offset_s)),
        None => "?".to_string(),
    };
    match agent.status.as_str() {
        "running" | "quiet" => (
            StepState::Now,
            when,
            crate::agents_view::format_running(agent.started_at, Some(as_of)),
            format!("{doing}{by}"),
        ),
        "failed" | "lost" => (
            StepState::Failed,
            when,
            "?".to_string(),
            format!("{role_word} {} ({doing}){by}", agent.status),
        ),
        _ => (
            StepState::Done,
            when,
            "?".to_string(),
            format!("{role_word} {} ({doing}){by}", agent.status),
        ),
    }
}

/// Fill the timeline's `unknown` worker and review steps from the
/// snapshot's agent rows. The server names `no worker recorded`
/// while the snapshot still lists the live row (its agent lookup
/// uses another repo spelling), so without this a running worker
/// reads `?` while the ticket works.
fn fill_unknown_from_agents(
    steps: &mut [Step],
    agents: &[AgentFact],
    as_of: f64,
    tz_offset_s: Option<i64>,
) {
    let done_at = steps.iter().rposition(|step| {
        (step.id == "merged" || step.id == "closed") && step.state == StepState::Done
    });
    for (id, role) in [("worker", "worker"), ("review", "reviewer")] {
        let filled = steps
            .iter()
            .any(|step| step.id == id && step.state != StepState::Unknown);
        if filled {
            continue;
        }
        let index = steps.iter().position(|step| step.id == id);
        // A done merge or close proves the work is over: never fill
        // a live row behind it, or the ladder would read running on
        // a merged ticket.
        if let (Some(index), Some(done_at)) = (index, done_at) {
            if index < done_at {
                continue;
            }
        }
        let Some(agent) = latest_agent_role(agents, role) else {
            continue;
        };
        let Some(step) = steps.iter_mut().find(|step| step.id == id) else {
            continue;
        };
        let (state, when, for_dur, detail) = agent_fill(agent, role, as_of, tz_offset_s);
        step.state = state;
        step.when = when;
        step.for_dur = for_dur;
        step.detail = reword_claimed(&detail);
    }
}

/// Normalise the server's rows so the ladder tells one story:
/// once Merged or Closed is done, an earlier now, waiting, next or
/// failed row is history the server never rewrote and reads `?`
/// with no duration; past the current step a live or waiting row is
/// plain future (`○` next), never a second accent. Exactly one row
/// stays current.
fn normalise_timeline(steps: &mut [Step]) {
    if let Some(done_at) = steps.iter().rposition(|step| {
        (step.id == "merged" || step.id == "closed") && step.state == StepState::Done
    }) {
        for step in &mut steps[..done_at] {
            if matches!(
                step.state,
                StepState::Now | StepState::Waiting | StepState::Next | StepState::Failed
            ) {
                step.state = StepState::Unknown;
                step.for_dur = "?".to_string();
            }
        }
    }
    if let Some(current) = now_step_index(steps) {
        for step in &mut steps[current + 1..] {
            if matches!(step.state, StepState::Now | StepState::Waiting) {
                step.state = StepState::Next;
                step.for_dur = "?".to_string();
            }
        }
    }
}

/// The pull number the timeline names (`pull 1779 merged`), for
/// the header when the snapshot row carries none. `None` when the
/// document names no pull, so the header reads `pull ?`.
pub fn timeline_pull(doc: &crate::model::TimelineDoc) -> Option<u64> {
    doc.steps
        .iter()
        .find(|row| row.step == "pull")
        .and_then(|row| row.detail.strip_prefix("pull "))
        .and_then(|rest| rest.split_whitespace().next())
        .and_then(|number| number.parse::<u64>().ok())
}

/// The current step's index: the first now, failed, waiting or
/// next row in ladder order, like the server's first-waiting
/// promotion, so the step-1 ladder and the timeline ladder name
/// the same step. The box bolds only this row: a state-keyed
/// bold would paint every now row while the now line names one.
pub fn now_step_index(steps: &[Step]) -> Option<usize> {
    steps
        .iter()
        .position(|step| {
            matches!(
                step.state,
                StepState::Now | StepState::Failed | StepState::Waiting | StepState::Next
            )
        })
        .or_else(|| steps.iter().rposition(|step| step.state == StepState::Done))
}

/// The current step: the first now, failed, waiting or next row
/// in ladder order, like the server's first-waiting promotion, so
/// the step-1 ladder and the timeline ladder name the same step.
pub fn now_step(steps: &[Step]) -> Option<&Step> {
    now_step_index(steps).and_then(|index| steps.get(index))
}

/// The `Now <state>: <step>, <reason>` line. The live step reads
/// without its state word (`Now: Worker running, ...`): `Now now:`
/// repeats itself.
pub fn now_line(steps: &[Step]) -> String {
    match now_step(steps) {
        Some(step) if step.state == StepState::Now => {
            format!("Now: {}, {}", step.name, step.detail)
        }
        Some(step) => format!("Now {}: {}, {}", step.state.word(), step.name, step.detail),
        None => "Now unknown: no steps".to_string(),
    }
}

/// The header: title, project, round, pull number, time since filed
/// and the `data as of` age. The filed age always reads `?`: the
/// snapshot never names the filed time, only the current stage's
/// entry, so step 1 never prints it as filed.
pub fn header_lines(facts: &TicketFacts, _now: f64, age_s: u64) -> Vec<String> {
    let mut lines = Vec::new();
    let title = crate::render::clean(&facts.title);
    lines.push(format!("{} ({}#{})", title, facts.repo, facts.number));
    let mut meta = format!("project {}", facts.project);
    if facts.round_known {
        meta.push_str(&format!("  round {}", facts.round));
    }
    match facts.pull {
        Some(number) => meta.push_str(&format!("  pull {number}")),
        None => meta.push_str("  pull ?"),
    }
    meta.push_str("  filed ? ago");
    lines.push(meta);
    lines.push(format!("data as of {}", crate::words::age_old(age_s)));
    lines
}

/// The header from a timeline document. The filed age reads the
/// timeline's own filed step, never the snapshot's stage-entry
/// stamp, so the two sources never disagree on the clock. The age
/// reads the compact words (`3d`), never the running column's
/// zero-padded shape (`3d00`); a fresh stamp reads `filed just
/// now` with no `ago`.
pub fn timeline_header_lines(
    doc: &crate::model::TimelineDoc,
    project: &str,
    round: Option<u64>,
    pull: Option<u64>,
    now: f64,
    age_s: u64,
) -> Vec<String> {
    let mut lines = Vec::new();
    let title = crate::render::clean(&doc.title);
    lines.push(format!("{} ({})", title, crate::render::clean(&doc.ref_)));
    let mut meta = format!("project {}", crate::render::clean(project));
    match round {
        Some(round) => meta.push_str(&format!("  round {round}")),
        None => meta.push_str("  round ?"),
    }
    match pull {
        Some(number) => meta.push_str(&format!("  pull {number}")),
        None => meta.push_str("  pull ?"),
    }
    let filed_at = doc
        .steps
        .iter()
        .find(|row| row.step == "filed")
        .and_then(|row| row.at);
    let filed = match filed_at.and_then(|at| crate::agents_view::running_secs(Some(at), Some(now)))
    {
        // A fresh stamp reads `just now` with no `ago`: the compact
        // words already say `just now` under five seconds, so
        // matching their word keeps one threshold and never reads
        // `filed just now ago`.
        Some(secs) => {
            let age = crate::words::compact_age(secs);
            if age == crate::words::JUST_NOW {
                age
            } else {
                format!("{age} ago")
            }
        }
        None => "? ago".to_string(),
    };
    meta.push_str(&format!("  filed {filed}"));
    lines.push(meta);
    lines.push(format!("data as of {}", crate::words::age_old(age_s)));
    lines
}

/// The recent-events list below the ladder; repeats arrive folded
/// (`x3`), so one row per event.
pub fn render_events(
    doc: &crate::model::TimelineDoc,
    _width: usize,
    _ascii: bool,
    tz_offset_s: Option<i64>,
) -> Vec<String> {
    let mut lines = vec!["Recent events (repeats folded)".to_string()];
    if doc.events.is_empty() {
        lines.push("no events".to_string());
        return lines;
    }
    for event in &doc.events {
        let when = clock_text(event.at, tz_offset_s);
        let count = match event.count {
            Some(count) if count > 1 => format!(" x{count}"),
            _ => String::new(),
        };
        let kind = crate::render::clean(&event.kind);
        let mut text = reword_claimed(&crate::render::clean(&event.text));
        // The server repeats the kind at the head of some texts
        // (`wait: take x15` for kind `wait`); the line already names
        // the kind, so a repeated head reads twice.
        if !kind.is_empty() {
            for prefix in [format!("{kind}: "), format!("{kind} ")] {
                if let Some(rest) = text.strip_prefix(&prefix) {
                    text = rest.to_string();
                    break;
                }
            }
        }
        if text.is_empty() {
            text = "·".to_string();
        }
        lines.push(format!("{when} {kind} {text}{count}"));
    }
    if doc.truncated {
        lines.push("truncated".to_string());
    }
    lines
}

/// One ladder line: the text plus the state spans the box
/// paints (the glyph-plus-word cells, bold on the now step).
/// Every line fits `width`: detail text the columns cannot hold
/// folds onto continuation rows, so the box never rewraps (and
/// never cuts) a ladder row.
#[derive(Debug, Clone, PartialEq)]
pub struct LadderLine {
    pub text: String,
    pub spans: Vec<crate::table::ToneSpan>,
}

/// The ladder as box lines: the five-column table at 60 columns and
/// up, two lines per step below (when and for on the first line, the
/// state cell and detail on the second). Text is never cut: detail
/// the columns cannot hold folds onto continuation rows.
pub fn render_ladder(
    steps: &[Step],
    _now: f64,
    _age_s: u64,
    width: usize,
    ascii: bool,
) -> Vec<String> {
    ladder_lines(steps, width, ascii)
        .into_iter()
        .map(|line| line.text)
        .collect()
}

/// The ladder lines with their state spans, each fitting `width`.
/// The five-column table reads at 60 columns and up; below that
/// each step takes two lines (when and for beside the step name,
/// the state cell and detail on the second line).
pub fn ladder_lines(steps: &[Step], width: usize, ascii: bool) -> Vec<LadderLine> {
    if width < 60 {
        return ladder_lines_narrow(steps, ascii);
    }
    // Only the current row reads bold: bolding every now row
    // would paint steps the now line never names, and leave a
    // next-state current row dim instead of bold.
    let current = now_step_index(steps);
    let state_cells: Vec<String> = steps
        .iter()
        .map(|step| state_cell(step.state, ascii))
        .collect();
    let state_w = state_cells
        .iter()
        .map(|cell| crate::table::display_width(cell))
        .max()
        .unwrap_or(5)
        .max(crate::table::display_width("STATE"));
    let step_w = steps
        .iter()
        .map(|step| crate::table::display_width(step.name))
        .max()
        .unwrap_or(4)
        .max(crate::table::display_width("STEP"));
    let when_w = steps
        .iter()
        .map(|step| crate::table::display_width(&step.when))
        .max()
        .unwrap_or(4)
        .max(crate::table::display_width("WHEN"));
    let for_w = steps
        .iter()
        .map(|step| crate::table::display_width(&step.for_dur))
        .max()
        .unwrap_or(3)
        .max(crate::table::display_width("FOR"));
    let fixed_w = state_w + step_w + when_w + for_w + 4;
    let detail_w = width.saturating_sub(fixed_w).max(10);
    let pad = |text: &str, want: usize| {
        let w = crate::table::display_width(text);
        format!("{text}{}", " ".repeat(want.saturating_sub(w)))
    };
    let blank = format!(
        "{} {} {} {} ",
        " ".repeat(state_w),
        " ".repeat(step_w),
        " ".repeat(when_w),
        " ".repeat(for_w),
    );
    let mut lines = vec![LadderLine {
        text: format!(
            "{} {} {} {} DETAIL",
            pad("STATE", state_w),
            pad("STEP", step_w),
            pad("WHEN", when_w),
            pad("FOR", for_w),
        ),
        spans: Vec::new(),
    }];
    let push_row = |cell: &str,
                    state: StepState,
                    bold: bool,
                    name: &str,
                    when: &str,
                    for_dur: &str,
                    detail: &str,
                    lines: &mut Vec<LadderLine>| {
        let cell_w = crate::table::display_width(cell);
        let head = format!(
            "{} {} {} {} ",
            pad(cell, state_w),
            pad(name, step_w),
            pad(when, when_w),
            pad(for_dur, for_w),
        );
        let mut chunks = fold_detail(detail, detail_w);
        let first = chunks.drain(..1);
        let first = first.into_iter().next().unwrap_or_default();
        lines.push(LadderLine {
            text: format!("{head}{first}"),
            spans: vec![crate::table::ToneSpan {
                start: 0,
                end: cell_w,
                tone: state.tone(),
                bold,
            }],
        });
        for chunk in chunks {
            lines.push(LadderLine {
                text: format!("{blank}{chunk}"),
                spans: Vec::new(),
            });
        }
    };
    for (index, (step, cell)) in steps.iter().zip(state_cells.iter()).enumerate() {
        let detail = crate::render::clean(&step.detail);
        push_row(
            cell,
            step.state,
            Some(index) == current,
            step.name,
            &step.when,
            &step.for_dur,
            &detail,
            &mut lines,
        );
        for sub in &step.sub {
            let mark = if ascii { "L" } else { "└" };
            let detail = format!("{mark} {}", crate::render::clean(&sub.detail));
            push_row(
                &state_cell(sub.state, ascii),
                sub.state,
                false,
                "",
                &sub.when,
                &sub.for_dur,
                &detail,
                &mut lines,
            );
        }
    }
    lines
}

/// Fold detail text to the detail width, word by word; a word
/// longer than the width hard-splits, so a long URL still fits.
fn fold_detail(detail: &str, width: usize) -> Vec<String> {
    use unicode_width::UnicodeWidthChar;
    let width = width.max(1);
    let mut chunks = vec![String::new()];
    for word in detail.split(' ').filter(|word| !word.is_empty()) {
        if crate::table::display_width(word) > width {
            let mut rest = word;
            while crate::table::display_width(rest) > width {
                let mut cut = String::new();
                let mut used = 0usize;
                for ch in rest.chars() {
                    // No `max(1)`: the cut fills by the same
                    // display-width ruler the word measured with,
                    // so a combining mark never steals a column.
                    let cell = UnicodeWidthChar::width(ch).unwrap_or(0);
                    if !cut.is_empty() && used + cell > width {
                        break;
                    }
                    cut.push(ch);
                    used += cell;
                }
                if cut.is_empty() {
                    break;
                }
                if !chunks.last().expect("a chunk reads").is_empty() {
                    chunks.push(String::new());
                }
                chunks.last_mut().expect("a chunk reads").push_str(&cut);
                chunks.push(String::new());
                rest = &rest[cut.len()..];
            }
            if rest.is_empty() {
                continue;
            }
            if !chunks.last().expect("a chunk reads").is_empty() {
                chunks.push(String::new());
            }
            chunks.last_mut().expect("a chunk reads").push_str(rest);
            continue;
        }
        let last = chunks.last_mut().expect("a chunk reads");
        let add = crate::table::display_width(word) + usize::from(!last.is_empty());
        if crate::table::display_width(last.as_str()) + add > width {
            chunks.push(word.to_string());
        } else {
            if !last.is_empty() {
                last.push(' ');
            }
            last.push_str(word);
        }
    }
    if chunks.len() == 1 && chunks[0].is_empty() && detail.trim().is_empty() {
        return vec![String::new()];
    }
    while chunks.len() > 1 && chunks.last().is_some_and(|chunk| chunk.is_empty()) {
        chunks.pop();
    }
    chunks
}

fn ladder_lines_narrow(steps: &[Step], ascii: bool) -> Vec<LadderLine> {
    // The header mirrors the two-line rows below: when and for
    // beside the step name, the state cell and detail beneath.
    let mut lines = vec![
        LadderLine {
            text: "STEP WHEN FOR".to_string(),
            spans: Vec::new(),
        },
        LadderLine {
            text: "STATE DETAIL".to_string(),
            spans: Vec::new(),
        },
    ];
    // Like the wide table, only the current row reads bold.
    let current = now_step_index(steps);
    for (index, step) in steps.iter().enumerate() {
        lines.push(LadderLine {
            text: format!("{}  {}  {}", step.name, step.when, step.for_dur),
            spans: Vec::new(),
        });
        let cell = state_cell(step.state, ascii);
        let cell_w = crate::table::display_width(&cell);
        lines.push(LadderLine {
            text: format!("{cell}  {}", step.detail),
            spans: vec![crate::table::ToneSpan {
                start: 0,
                end: cell_w,
                tone: step.state.tone(),
                bold: Some(index) == current,
            }],
        });
        for sub in &step.sub {
            let mark = if ascii { "L" } else { "└" };
            lines.push(LadderLine {
                text: format!("{mark} {}  {}", sub.when, sub.for_dur),
                spans: Vec::new(),
            });
            let cell = state_cell(sub.state, ascii);
            let cell_w = crate::table::display_width(&cell);
            lines.push(LadderLine {
                text: format!("{cell}  {}", sub.detail),
                spans: vec![crate::table::ToneSpan {
                    start: 0,
                    end: cell_w,
                    tone: sub.state.tone(),
                    bold: false,
                }],
            });
        }
    }
    lines
}

/// The plain form: header, the now line and the table with no box
/// and no cut text, for pasting into a chat.
pub fn plain_log_lines(
    facts: &TicketFacts,
    steps: &[Step],
    events: Option<&crate::model::TimelineDoc>,
    now: f64,
    age_s: u64,
    ascii: bool,
) -> Vec<String> {
    let mut lines = header_lines(facts, now, age_s);
    lines.push(now_line(steps));
    lines.extend(render_ladder(steps, now, age_s, usize::MAX, ascii));
    if let Some(doc) = events {
        lines.extend(render_events(doc, usize::MAX, ascii, facts.tz_offset_s));
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;

    fn running_facts() -> TicketFacts {
        TicketFacts {
            title: "Review the dashboard patch".to_string(),
            project: "proj-a".to_string(),
            repo: "repo-a".to_string(),
            number: 42,
            stage: "working".to_string(),
            round: 1,
            round_known: true,
            pull: None,
            since: Some(1_794_091_336.0),
            wait: String::new(),
            blocked_by: vec![],
            hold_reason: String::new(),
            tz_offset_s: Some(0),
            agents: vec![AgentFact {
                role: "worker".to_string(),
                started_at: Some(1_794_091_336.0),
                status: "running".to_string(),
                activity: "running the checks".to_string(),
                started_by: "loop".to_string(),
            }],
        }
    }

    #[test]
    fn ladder_lists_the_eleven_snapshot_steps_in_order() {
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        let ids: Vec<&str> = steps.iter().map(|step| step.id).collect();
        assert_eq!(
            ids,
            vec![
                "filed", "ready", "taken", "worker", "pull", "review", "fixes", "checks",
                "approved", "merged", "closed",
            ],
            "step 1 hides UI review: the snapshot names no requirement"
        );
        let names: Vec<&str> = steps.iter().map(|step| step.name).collect();
        assert_eq!(
            names,
            vec![
                "Filed",
                "Ready",
                "Taken by a worker",
                "Worker running",
                "Pull request",
                "Code review",
                "Fix rounds",
                "Checks green",
                "Approved",
                "Merged",
                "Closed",
            ]
        );
    }

    #[test]
    fn running_shape_marks_worker_now_and_pull_unknown() {
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        // The snapshot never names the filed time, so Filed reads
        // unknown even while the worker runs.
        assert_eq!(by_id("filed").state, StepState::Unknown);
        assert_eq!(by_id("taken").state, StepState::Done);
        assert_eq!(by_id("worker").state, StepState::Now);
        assert!(by_id("worker").detail.contains("running the checks"));
        // No pull reads yet: plain future, never the waiting step.
        // The activity word `checks` never promotes checks: without
        // a pull the rollup reads unknown.
        assert_eq!(by_id("pull").state, StepState::Next);
        assert_eq!(by_id("pull").when_text(), "?");
        assert_eq!(by_id("checks").state, StepState::Unknown);
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "worker");
        assert_eq!(
            now_line(&steps),
            format!("Now: Worker running, {}", by_id("worker").detail)
        );
        assert_single_current(&steps);
    }

    #[test]
    fn review_shape_with_two_rounds_waits_on_review() {
        let mut facts = running_facts();
        facts.stage = "in review".to_string();
        facts.round = 2;
        facts.pull = Some(91);
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("pull").state, StepState::Done);
        assert!(by_id("pull").detail.contains("91"));
        // The finished worker row is history, never failed: the
        // ticket moved past the run.
        assert_eq!(by_id("worker").state, StepState::Done);
        assert_eq!(by_id("review").state, StepState::Now);
        // Past rounds are history too: the review itself is the one
        // live step, never two nows at once.
        assert_eq!(by_id("fixes").state, StepState::Done);
        assert!(
            by_id("fixes").detail.contains("round 2"),
            "got {:?}",
            by_id("fixes").detail
        );
        assert!(
            by_id("fixes").sub.is_empty(),
            "step 1 has no per-round rows: the snapshot names none"
        );
        assert_single_current(&steps);
    }

    #[test]
    fn review_shape_without_a_worker_row_still_waits_on_review() {
        // The worker row is gone but the stage proves the run: every
        // earlier step reads done, never next or waiting.
        let mut facts = running_facts();
        facts.stage = "in review".to_string();
        facts.round = 1;
        facts.pull = Some(91);
        facts.agents.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        for id in ["ready", "taken", "worker", "pull"] {
            assert!(
                matches!(by_id(id).state, StepState::Done | StepState::Unknown),
                "{id} reads {:?}, never next or waiting",
                by_id(id).state
            );
        }
        assert_eq!(by_id("review").state, StepState::Now);
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "review");
        assert_single_current(&steps);
    }

    #[test]
    fn merged_shape_closes_the_ladder() {
        let mut facts = running_facts();
        facts.stage = "merged".to_string();
        facts.round = 2;
        facts.pull = Some(88);
        facts.agents.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("merged").state, StepState::Done);
        assert!(by_id("merged").detail.contains("88"));
        assert_eq!(by_id("approved").state, StepState::Done);
        assert_eq!(by_id("checks").state, StepState::Done);
        assert_eq!(by_id("closed").state, StepState::Unknown);
        // The finished ladder names its last done step, never a
        // waiting pull or a failed worker.
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "merged");
        assert_single_current(&steps);
    }

    #[test]
    fn merged_shape_without_a_pull_number_still_reads_done() {
        // A real merged ticket carries no pull number in the
        // snapshot: the stage proves the pull, so it reads done with
        // an honest detail, never `Now waiting: Pull request`.
        let mut facts = running_facts();
        facts.stage = "merged".to_string();
        facts.pull = None;
        facts.agents.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("pull").state, StepState::Done);
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "merged");
        assert!(now_line(&steps).contains("Merged"));
        assert_single_current(&steps);
    }

    /// The timeline header files the age in the compact words,
    /// never the running column's zero-padded shape: three days
    /// reads `filed 3d ago`, not `filed 3d00 ago`.
    #[test]
    fn timeline_header_files_the_age_in_days_compactly() {
        let now = 1_794_091_436.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: now,
            steps: vec![timeline_step(
                "filed",
                "done",
                "open",
                Some(now - 3.0 * 86_400.0),
                None,
            )],
            events: vec![],
            truncated: false,
        };
        let header = timeline_header_lines(&doc, "proj-a", Some(1), None, now, 3);
        assert!(
            header.iter().any(|line| line.contains("filed 3d ago")),
            "the filed age reads compact, got {header:?}"
        );
        assert!(
            !header.iter().any(|line| line.contains("3d00")),
            "no zero-padded running word survives, got {header:?}"
        );
    }

    /// A just-filed ticket reads `filed just now` with no `ago`:
    /// the compact words already say `just now`, so appending the
    /// suffix would read `filed just now ago`.
    #[test]
    fn timeline_header_files_a_fresh_stamp_without_ago() {
        let now = 1_794_091_436.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: now,
            steps: vec![timeline_step("filed", "done", "open", Some(now), None)],
            events: vec![],
            truncated: false,
        };
        let header = timeline_header_lines(&doc, "proj-a", Some(1), None, now, 3);
        let filed = header.iter().find(|line| line.contains("filed")).unwrap();
        assert!(
            filed.contains("filed just now"),
            "a fresh stamp reads just now, got {header:?}"
        );
        assert!(
            !filed.contains("ago"),
            "no ago rides on a fresh stamp, got {header:?}"
        );
    }

    #[test]
    fn queued_shape_waits_on_ready_with_unknown_filed() {
        let mut facts = running_facts();
        facts.stage = "queued".to_string();
        facts.since = Some(1_794_091_336.0);
        facts.wait = "host load".to_string();
        facts.agents.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        // `since` names the queue entry, never the filed time.
        assert_eq!(by_id("filed").state, StepState::Unknown);
        assert_eq!(by_id("filed").when_text(), "?");
        assert_eq!(by_id("ready").state, StepState::Waiting);
        assert!(by_id("ready").detail.contains("host load"));
        let header = header_lines(&facts, 1_794_091_436.0, 60);
        assert!(
            header.iter().any(|line| line.contains("filed ? ago")),
            "the header never prints the queue entry as filed: {header:?}"
        );
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "ready");
        assert_single_current(&steps);
    }

    #[test]
    fn queued_shape_with_a_live_worker_row_reads_worker_current() {
        // The stage lags the row on live data: the snapshot still
        // reads queued while the worker row already runs. The row
        // is newer than the stage, so the worker step is current
        // and every earlier step reads done, never next.
        let mut facts = running_facts();
        facts.stage = "queued".to_string();
        facts.wait = "host load".to_string();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("ready").state, StepState::Done);
        assert_eq!(by_id("taken").state, StepState::Done);
        assert_eq!(by_id("worker").state, StepState::Now);
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "worker");
        assert!(now_line(&steps).contains("Worker running"));
        assert_single_current(&steps);
    }

    #[test]
    fn red_branch_shape_waits_with_the_reason() {
        let mut facts = running_facts();
        facts.stage = "blocked".to_string();
        facts.agents.clear();
        facts.wait = "default branch red".to_string();
        facts.blocked_by = vec![7];
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        // The reason stays on the waiting step; the future reads
        // plain next, never warn.
        assert_eq!(by_id("ready").state, StepState::Waiting);
        assert!(by_id("ready").detail.contains("default branch red"));
        assert_eq!(by_id("taken").state, StepState::Next);
        assert_eq!(by_id("worker").state, StepState::Next);
        let now = now_step(&steps).unwrap();
        assert_eq!(now.id, "ready");
        assert!(now_line(&steps).contains("Ready"));
        assert_single_current(&steps);
    }

    /// Exactly one step is current and only it reads bold or accent:
    /// the bold and the accent key on the now state, so a second now
    /// or waiting row would paint a step the now line never names.
    fn assert_single_current(steps: &[Step]) {
        let current = now_step(steps).expect("a ladder always names a current step");
        let live = steps
            .iter()
            .filter(|step| matches!(step.state, StepState::Now | StepState::Waiting))
            .count();
        assert!(
            live <= 1,
            "at most one live row, got {live}: {:?}",
            steps
                .iter()
                .map(|step| (step.id, step.state))
                .collect::<Vec<_>>()
        );
        for step in steps {
            if step.id != current.id {
                assert!(
                    !step.state.bold(),
                    "{:?} is bold beside the current step {:?}",
                    step.id,
                    current.id
                );
            }
        }
    }

    #[test]
    fn missing_times_read_unknown() {
        let mut facts = running_facts();
        facts.since = None;
        facts.agents.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("filed").state, StepState::Unknown);
        assert_eq!(by_id("filed").when_text(), "?");
        assert_eq!(by_id("filed").for_text(), "?");
        // The stage still proves the take even with no stamps:
        // history reads done with `?`, never waiting. The run
        // itself stays unknown while the ticket works and no row
        // joined: nothing proves the run.
        assert_eq!(by_id("taken").state, StepState::Done);
        assert_eq!(by_id("taken").when_text(), "?");
        assert_eq!(by_id("worker").state, StepState::Unknown);
        assert_eq!(by_id("worker").detail, "worker not seen");
        assert_single_current(&steps);
    }

    #[test]
    fn every_state_pairs_glyph_and_word_in_both_sets() {
        let cases = [
            (StepState::Done, "✓", 'v', "done"),
            (StepState::Now, "●", '>', "now"),
            (StepState::Waiting, "▲", '^', "waiting"),
            (StepState::Failed, "✕", 'x', "failed"),
            (StepState::Skipped, "–", '-', "skipped"),
            (StepState::Na, "·", '.', "n/a"),
            (StepState::Unknown, "?", '?', "unknown"),
            (StepState::Next, "○", 'o', "next"),
        ];
        for (state, glyph, ascii, word) in cases {
            assert_eq!(state_cell(state, false), format!("{glyph} {word}"));
            assert_eq!(state_cell(state, true), format!("{ascii} {word}"));
        }
    }

    #[test]
    fn no_ladder_line_carries_a_banned_word() {
        let shapes = vec![
            running_facts(),
            {
                let mut facts = running_facts();
                facts.stage = "in review".to_string();
                facts.round = 2;
                facts.pull = Some(91);
                facts
            },
            {
                let mut facts = running_facts();
                facts.stage = "merged".to_string();
                facts.pull = Some(88);
                facts.agents.clear();
                facts
            },
            {
                let mut facts = running_facts();
                facts.stage = "blocked".to_string();
                facts.agents.clear();
                facts.wait = "default branch red".to_string();
                facts
            },
            {
                let mut facts = running_facts();
                facts.stage = "blocked".to_string();
                facts.agents.clear();
                facts.wait = "already claimed by worker 1, start refused".to_string();
                facts
            },
        ];
        for facts in &shapes {
            let steps = ladder_from_facts(facts, 1_794_091_436.0);
            let lines = render_ladder(&steps, 1_794_091_436.0, 3, 94, false);
            let header = header_lines(facts, 1_794_091_436.0, 3);
            let now_text = now_line(&steps);
            for line in lines.iter().chain(header.iter()).chain([&now_text]) {
                for banned in crate::words::BANNED {
                    assert!(
                        !line.to_lowercase().contains(banned),
                        "banned {banned:?} in {line:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn fallback_wait_text_loses_the_claim_word() {
        // The snapshot wait words reach the Ready detail reworded:
        // an `already claimed by` wait reads taken, never with the
        // claim word, and the wait is never labelled first.
        let mut facts = running_facts();
        facts.stage = "blocked".to_string();
        facts.agents.clear();
        facts.wait = "already claimed by worker 1, start refused".to_string();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let ready = steps.iter().find(|step| step.id == "ready").unwrap();
        assert_eq!(
            ready.detail,
            "waiting: already taken by worker 1, start refused"
        );
        assert!(
            !ready.detail.to_lowercase().contains("claim"),
            "claim word in {:?}",
            ready.detail
        );
    }

    #[test]
    fn wide_table_names_all_five_columns() {
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        let lines = render_ladder(&steps, 1_794_091_436.0, 3, 94, false);
        assert!(
            lines[0].contains("STATE")
                && lines[0].contains("STEP")
                && lines[0].contains("WHEN")
                && lines[0].contains("FOR")
                && lines[0].contains("DETAIL"),
            "got {:?}",
            lines[0]
        );
        assert!(lines.iter().any(|line| line.contains("Taken by a worker")));
    }

    #[test]
    fn ladder_width_rules_at_five_widths() {
        // The table reads at 60 columns and up with one row per
        // step where the detail fits; below 60 each step takes two
        // lines (when and for beside the name, the state cell and
        // detail on the second line).
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        for width in [120, 94] {
            let lines = render_ladder(&steps, 1_794_091_436.0, 3, width, false);
            assert!(lines[0].contains("STATE"), "the table heads at {width}");
            assert_eq!(lines.len(), steps.len() + 1, "one row per step at {width}");
            for line in &lines {
                assert!(
                    crate::table::display_width(line) <= width,
                    "no row overflows at {width}, got {line:?}"
                );
            }
        }
        for width in [84, 74, 60] {
            let lines = render_ladder(&steps, 1_794_091_436.0, 3, width, false);
            assert!(lines[0].contains("STATE"), "the table heads at {width}");
            for line in &lines {
                assert!(
                    crate::table::display_width(line) <= width,
                    "no row overflows at {width}, got {line:?}"
                );
            }
        }
        for width in [59, 58, 40] {
            let lines = render_ladder(&steps, 1_794_091_436.0, 3, width, false);
            assert_eq!(
                lines.len(),
                steps.len() * 2 + 2,
                "two rows per step at {width}"
            );
            assert!(
                lines[0].contains("STEP") && lines[1].contains("STATE"),
                "the narrow header mirrors the two-line rows at {width}: {lines:?}"
            );
        }
    }

    #[test]
    fn narrow_width_wraps_each_step_over_two_lines() {
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        let lines = render_ladder(&steps, 1_794_091_436.0, 3, 58, false);
        let rows: Vec<&String> = lines.iter().skip(2).collect();
        assert_eq!(rows.len(), steps.len() * 2);
        assert!(rows[1].contains("done") || rows[1].contains("now"));
    }

    #[test]
    fn fold_detail_counts_stacked_combining_marks_as_zero_columns() {
        // A combining mark rides its base with no column of its
        // own: the cut fills by the display-width ruler, so a mark
        // never steals a column or strands at the next row's start.
        assert_eq!(crate::table::display_width("abcd\u{301}efgh"), 8);
        assert_eq!(
            fold_detail("abcd\u{301}efgh", 4),
            vec!["abcd\u{301}".to_string(), "efgh".to_string()]
        );
        // Stacked marks on one base hold no columns together.
        assert_eq!(crate::table::display_width("a\u{301}\u{327}bcdefgh"), 8);
        assert_eq!(
            fold_detail("a\u{301}\u{327}bcdefgh", 4),
            vec!["a\u{301}\u{327}bcd".to_string(), "efgh".to_string()]
        );
    }

    #[test]
    fn timeline_steps_map_with_sub_rows_and_events() {
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: 1_794_091_436.0,
            steps: vec![
                crate::model::TimelineStep {
                    step: "filed".to_string(),
                    state: "done".to_string(),
                    detail: "open".to_string(),
                    at: Some(1_794_086_336.0),
                    until: None,
                    approx: false,
                    count: None,
                },
                crate::model::TimelineStep {
                    step: "fixes".to_string(),
                    state: "now".to_string(),
                    detail: "2 rounds".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: Some(2),
                },
                crate::model::TimelineStep {
                    step: "fixes".to_string(),
                    state: "failed".to_string(),
                    detail: "round 1 of 2: 3 findings".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
                crate::model::TimelineStep {
                    step: "ui_review".to_string(),
                    state: "unknown".to_string(),
                    detail: "required, no record kind yet".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
            ],
            events: vec![crate::model::TimelineEvent {
                at: Some(1_794_091_336.0),
                kind: "wait".to_string(),
                text: "day cap reached x3".to_string(),
                count: Some(3),
            }],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        assert!(steps.iter().any(|step| step.id == "ui_review"));
        let fixes = steps.iter().find(|step| step.id == "fixes").unwrap();
        assert_eq!(fixes.sub.len(), 1);
        assert!(fixes.sub[0].detail.contains("round 1 of 2"));
        let lines = render_ladder(&steps, 1_794_091_436.0, 3, 94, false);
        assert!(lines.iter().any(|line| line.contains("└ round 1 of 2")));
        let events = render_events(&doc, 94, false, Some(0));
        assert!(events[0].contains("Recent events"));
        assert!(events
            .iter()
            .any(|line| line.contains("day cap reached x3")));
    }

    #[test]
    fn timeline_without_ui_requirement_hides_the_step() {
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: String::new(),
            as_of: 1_794_091_436.0,
            steps: vec![crate::model::TimelineStep {
                step: "ui_review".to_string(),
                state: "na".to_string(),
                detail: "not required".to_string(),
                at: None,
                until: None,
                approx: false,
                count: None,
            }],
            events: vec![],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        assert!(steps.iter().all(|step| step.id != "ui_review"));
    }

    #[test]
    fn claimed_server_phrasings_reword_to_taken() {
        assert_eq!(reword_claimed("claimed"), "taken by a worker");
        assert_eq!(reword_claimed("not claimed yet"), "no worker yet");
        assert_eq!(reword_claimed("claimed by worker 1"), "taken by worker 1");
        assert_eq!(
            reword_claimed("claimed by worker 1, released"),
            "taken by worker 1, released"
        );
        assert_eq!(reword_claimed("claim released"), "worker released");
        assert_eq!(
            reword_claimed("claim released (timeout)"),
            "worker released (timeout)"
        );
        assert_eq!(
            reword_claimed("gave up, claim released"),
            "gave up, worker released"
        );
    }

    /// The events list names the kind once: the server repeats
    /// it at the head of some texts (`wait: take x15`), and the
    /// line would otherwise read `wait wait: take x15`.
    #[test]
    fn repeated_event_kinds_read_once() {
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: 1_794_091_436.0,
            steps: vec![],
            events: vec![
                crate::model::TimelineEvent {
                    at: Some(1_794_091_336.0),
                    kind: "wait".to_string(),
                    text: "wait: take x15".to_string(),
                    count: None,
                },
                crate::model::TimelineEvent {
                    at: Some(1_794_091_336.0),
                    kind: "wait".to_string(),
                    text: "day cap reached".to_string(),
                    count: None,
                },
            ],
            truncated: false,
        };
        let events = render_events(&doc, 94, false, Some(0));
        assert!(
            events.iter().any(|line| line.contains("wait take x15")),
            "the kind reads once, got {events:?}"
        );
        assert!(
            events.iter().all(|line| !line.contains("wait wait")),
            "no line repeats the kind, got {events:?}"
        );
        assert!(
            events
                .iter()
                .any(|line| line.contains("wait day cap reached")),
            "an unrepeated text keeps its kind, got {events:?}"
        );
    }

    /// The taken detail never repeats the step name: the name
    /// already says a worker took it, so the detail names the
    /// starter or stays empty.
    #[test]
    fn taken_detail_never_repeats_the_step_name() {
        let mut facts = TicketFacts {
            title: "Work the patch".to_string(),
            project: "proj-a".to_string(),
            repo: "repo-a".to_string(),
            number: 41,
            stage: "working".to_string(),
            agents: vec![AgentFact {
                role: "worker".to_string(),
                started_at: Some(1_794_091_336.0),
                status: "running".to_string(),
                activity: "running the checks".to_string(),
                started_by: "loop".to_string(),
            }],
            ..Default::default()
        };
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let taken = steps.iter().find(|step| step.id == "taken").unwrap();
        assert_eq!(taken.detail, "started by loop");
        facts.agents[0].started_by.clear();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let taken = steps.iter().find(|step| step.id == "taken").unwrap();
        assert_eq!(taken.detail, "·");
        facts.agents.clear();
        facts.stage = "in review".to_string();
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let taken = steps.iter().find(|step| step.id == "taken").unwrap();
        assert_eq!(taken.detail, "·");
    }

    #[test]
    fn unlisted_claim_phrasings_still_lose_the_claim_word() {
        // The fallback is closed: a future server phrasing reaches
        // the screen reworded, never with the claim word.
        for text in [
            "claim pending",
            "Claim pending",
            "CLAIM PENDING",
            "claim holding for review",
            "re-claimed",
            "Claimed",
            "Claimed by worker 1",
            "worker 1 claims the ticket",
        ] {
            let out = reword_claimed(text);
            assert!(
                !out.to_lowercase().contains("claim"),
                "claim word survives in {out:?} from {text:?}"
            );
        }
    }

    #[test]
    fn timeline_server_phrasings_carry_no_banned_word() {
        // Every claim phrasing `build_timeline` emits, through the
        // timeline ladder and the events list.
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of: 1_794_091_436.0,
            steps: vec![
                crate::model::TimelineStep {
                    step: "taken".to_string(),
                    state: "done".to_string(),
                    detail: "claimed by worker 1, released".to_string(),
                    at: Some(1_794_086_336.0),
                    until: None,
                    approx: false,
                    count: None,
                },
                crate::model::TimelineStep {
                    step: "worker".to_string(),
                    state: "waiting".to_string(),
                    detail: "not claimed yet".to_string(),
                    at: None,
                    until: None,
                    approx: false,
                    count: None,
                },
            ],
            events: vec![
                crate::model::TimelineEvent {
                    at: Some(1_794_091_336.0),
                    kind: "release".to_string(),
                    text: "claim released (timeout)".to_string(),
                    count: None,
                },
                crate::model::TimelineEvent {
                    at: Some(1_794_091_336.0),
                    kind: "give-up".to_string(),
                    text: "gave up, claim released".to_string(),
                    count: None,
                },
            ],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        let lines = render_ladder(&steps, 1_794_091_436.0, 3, 94, false);
        let events = render_events(&doc, 94, false, Some(0));
        assert!(lines.iter().any(|line| line.contains("taken by worker 1")));
        for line in lines.iter().chain(events.iter()) {
            for banned in crate::words::BANNED {
                assert!(
                    !line.to_lowercase().contains(banned),
                    "banned {banned:?} in {line:?}"
                );
            }
            assert!(
                !line.to_lowercase().contains("claim"),
                "claim word in {line:?}"
            );
        }
    }

    #[test]
    fn ref_parsing_names_repo_and_number() {
        assert_eq!(parse_ref("repo-a#42"), Some(("repo-a".to_string(), 42)));
        assert_eq!(parse_ref("repo-a42"), None);
        assert_eq!(parse_ref("repo-a#0"), None);
        assert_eq!(parse_ref("#42"), None);
    }

    #[test]
    fn ref_parsing_agrees_with_ticket_parts() {
        // The split lives in `words::ticket_parts`; `parse_ref`
        // only adds the entry policy, so canonical and broken refs
        // read the same through both, and only the policy cases
        // diverge on purpose.
        for text in [
            "repo-a#42",
            "my-org/my-repo#12",
            "repo-a42",
            "#42",
            "repo-a#",
            "repo-a#x",
            "a#b#c",
            "deps:example-tool",
            "",
        ] {
            assert_eq!(
                parse_ref(text),
                crate::words::ticket_parts(text).map(|(repo, number)| (repo.to_string(), number)),
                "drift on {text:?}",
            );
        }
        // The stricter entry policy: a nonzero number, no
        // whitespace in the repo, no extra `#`.
        for text in ["repo-a#0", " repo-a#42", "repo-a #42", "a#1#2"] {
            assert_eq!(parse_ref(text), None, "entry policy slips on {text:?}");
        }
    }

    #[test]
    fn approximate_times_carry_the_tilde() {
        // Snapshot poll-time readings are approximate: the worker
        // times step 1 still names carry the tilde, while the
        // unknown stamps read `?`.
        let steps = ladder_from_facts(&running_facts(), 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert!(
            by_id("taken").when_text().starts_with('~'),
            "snapshot times are approximate, got {:?}",
            by_id("taken").when_text()
        );
        assert!(
            by_id("worker").when_text().starts_with('~'),
            "snapshot times are approximate, got {:?}",
            by_id("worker").when_text()
        );
        assert_eq!(by_id("filed").when_text(), "?");
    }

    #[test]
    fn header_names_title_project_round_pull_and_age() {
        let mut facts = running_facts();
        facts.pull = Some(91);
        let header = header_lines(&facts, 1_794_091_436.0, 3);
        let joined = header.join("\n");
        assert!(joined.contains("Review the dashboard patch"), "{joined:?}");
        assert!(joined.contains("proj-a"), "{joined:?}");
        assert!(joined.contains("round 1"), "{joined:?}");
        assert!(joined.contains("pull 91"), "{joined:?}");
        assert!(joined.contains("data as of"), "{joined:?}");
    }

    /// Exactly one ladder row reads bold, on the line the now
    /// line names, in both glyph sets and both layouts: a second
    /// bold row would mark a step that is not current.
    fn assert_single_bold(steps: &[Step]) {
        let current = now_step(steps).expect("a ladder always names a current step");
        for ascii in [false, true] {
            for width in [94usize, 58usize] {
                let lines = ladder_lines(steps, width, ascii);
                let bolded: Vec<usize> = lines
                    .iter()
                    .enumerate()
                    .filter(|(_, line)| line.spans.iter().any(|span| span.bold))
                    .map(|(index, _)| index)
                    .collect();
                assert_eq!(
                    bolded.len(),
                    1,
                    "exactly one bold row in ascii={ascii} width={width}, got {:?}",
                    bolded
                        .iter()
                        .map(|index| lines[*index].text.as_str())
                        .collect::<Vec<_>>()
                );
                // The wide table names the step on the bold line
                // itself; the narrow layout names it on the line
                // above the bold state cell.
                let names = if width < 60 {
                    lines[bolded[0] - 1].text.clone()
                } else {
                    lines[bolded[0]].text.clone()
                };
                assert!(
                    names.contains(current.name),
                    "the bold row names the current step {:?}, got {names:?}",
                    current.name,
                );
            }
        }
    }

    fn timeline_step(
        id: &str,
        state: &str,
        detail: &str,
        at: Option<f64>,
        until: Option<f64>,
    ) -> crate::model::TimelineStep {
        crate::model::TimelineStep {
            step: id.to_string(),
            state: state.to_string(),
            detail: detail.to_string(),
            at,
            until,
            approx: false,
            count: None,
        }
    }

    /// The real merged shape: the server leaves Checks green on
    /// now with the request time while Merged and Closed read
    /// done. The stale live row reads unknown and the now line
    /// names the last done step, never Checks green.
    #[test]
    fn merged_timeline_names_the_last_done_step() {
        let as_of = 1_794_103_420.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#40".to_string(),
            title: "Land the dashboard fix".to_string(),
            as_of,
            steps: vec![
                timeline_step("filed", "done", "open", Some(1_794_073_534.0), None),
                timeline_step("ready", "done", "no wait", Some(1_794_073_534.0), None),
                timeline_step(
                    "taken",
                    "done",
                    "claimed by worker 1, released",
                    Some(1_794_073_600.0),
                    None,
                ),
                timeline_step("worker", "unknown", "no worker recorded", None, None),
                timeline_step(
                    "pull",
                    "done",
                    "pull 1779 merged",
                    Some(1_794_100_849.0),
                    None,
                ),
                timeline_step("review", "unknown", "no review recorded", None, None),
                timeline_step("checks", "now", "0 pending", Some(as_of), None),
                timeline_step("approved", "unknown", "no approval recorded", None, None),
                timeline_step("merged", "done", "merged", Some(1_794_102_547.0), None),
                timeline_step("closed", "done", "closed", Some(1_794_102_548.0), None),
            ],
            events: vec![],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("checks").state, StepState::Unknown);
        assert_eq!(by_id("merged").state, StepState::Done);
        assert_eq!(by_id("closed").state, StepState::Done);
        let current = now_step(&steps).unwrap();
        assert_eq!(current.id, "closed");
        assert!(
            now_line(&steps).contains("Closed"),
            "the now line names the last done step, got {:?}",
            now_line(&steps)
        );
        assert_single_bold(&steps);
    }

    /// The real in-review shape: Code review waits while later
    /// rows still read now. Only the review row stays live (later
    /// live rows read plain future) and only it reads bold, even
    /// though its state is next rather than now.
    #[test]
    fn in_review_timeline_keeps_one_current_row() {
        let as_of = 1_794_091_436.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of,
            steps: vec![
                timeline_step("filed", "done", "open", Some(1_794_086_336.0), None),
                timeline_step("ready", "done", "no wait", Some(1_794_086_336.0), None),
                timeline_step(
                    "taken",
                    "done",
                    "taken by worker 1",
                    Some(1_794_086_400.0),
                    None,
                ),
                timeline_step(
                    "worker",
                    "done",
                    "worker 1 finished (ok)",
                    Some(1_794_086_400.0),
                    None,
                ),
                timeline_step("pull", "done", "pull 91 open", Some(1_794_087_000.0), None),
                timeline_step("review", "next", "waiting for review", None, None),
                timeline_step("fixes", "now", "2 rounds", None, None),
                timeline_step("checks", "now", "0 pending", Some(as_of), None),
                timeline_step("approved", "waiting", "not approved yet", None, None),
                timeline_step("merged", "waiting", "not merged yet", None, None),
                timeline_step("closed", "waiting", "open", None, None),
            ],
            events: vec![],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("review").state, StepState::Next);
        assert_eq!(by_id("fixes").state, StepState::Next);
        assert_eq!(by_id("checks").state, StepState::Next);
        assert_eq!(by_id("approved").state, StepState::Next);
        assert!(
            !steps.iter().any(|step| step.state == StepState::Waiting),
            "no waiting row survives past the current step"
        );
        let current = now_step(&steps).unwrap();
        assert_eq!(current.id, "review");
        assert!(
            now_line(&steps).contains("Code review"),
            "the now line names the review, got {:?}",
            now_line(&steps)
        );
        assert_single_bold(&steps);
    }

    fn running_worker_fact() -> AgentFact {
        AgentFact {
            role: "worker".to_string(),
            started_at: Some(1_794_088_336.0),
            status: "running".to_string(),
            activity: "running the checks".to_string(),
            started_by: "loop".to_string(),
        }
    }

    /// The timeline says `unknown` for the worker step while the
    /// snapshot still lists the running worker (the server looks
    /// its agents up under another repo spelling): the snapshot
    /// row fills the step and makes it current.
    #[test]
    fn snapshot_worker_fills_an_unknown_timeline_worker() {
        let as_of = 1_794_091_436.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#41".to_string(),
            title: "Sync the board twice".to_string(),
            as_of,
            steps: vec![
                timeline_step("filed", "done", "open", Some(1_794_086_336.0), None),
                timeline_step(
                    "taken",
                    "done",
                    "taken by worker 1",
                    Some(1_794_088_336.0),
                    None,
                ),
                timeline_step("worker", "unknown", "no worker recorded", None, None),
                timeline_step("pull", "unknown", "no pull yet", None, None),
                timeline_step("closed", "waiting", "open", None, None),
            ],
            events: vec![],
            truncated: false,
        };
        let agents = vec![running_worker_fact()];
        let steps = ladder_from_timeline(&doc, Some(0), &agents);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("worker").state, StepState::Now);
        assert!(by_id("worker").detail.contains("running the checks"));
        let current = now_step(&steps).unwrap();
        assert_eq!(current.id, "worker");
        assert_single_bold(&steps);
        // With no snapshot row the unknown stands: nothing is invented.
        let bare = ladder_from_timeline(&doc, Some(0), &[]);
        assert_eq!(
            bare.iter().find(|step| step.id == "worker").unwrap().state,
            StepState::Unknown
        );
    }

    /// A running reviewer fills an unknown review step the same
    /// way, making Code review current.
    #[test]
    fn snapshot_reviewer_fills_an_unknown_timeline_review() {
        let as_of = 1_794_091_436.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#42".to_string(),
            title: "Review the dashboard patch".to_string(),
            as_of,
            steps: vec![
                timeline_step("pull", "done", "pull 91 open", Some(1_794_087_000.0), None),
                timeline_step("review", "unknown", "no review recorded", None, None),
                timeline_step("closed", "waiting", "open", None, None),
            ],
            events: vec![],
            truncated: false,
        };
        let agents = vec![AgentFact {
            role: "reviewer".to_string(),
            started_at: Some(1_794_091_036.0),
            status: "running".to_string(),
            activity: "reviewing the dashboard patch".to_string(),
            started_by: "coordinator".to_string(),
        }];
        let steps = ladder_from_timeline(&doc, Some(0), &agents);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("review").state, StepState::Now);
        let current = now_step(&steps).unwrap();
        assert_eq!(current.id, "review");
        assert_single_bold(&steps);
    }

    /// A stale running row behind a done merge fills, then the
    /// merge normalisation demotes it: the ticket still reads
    /// merged, never running.
    #[test]
    fn stale_worker_behind_a_done_merge_stays_unknown() {
        let as_of = 1_794_103_420.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#40".to_string(),
            title: "Land the dashboard fix".to_string(),
            as_of,
            steps: vec![
                timeline_step("worker", "unknown", "no worker recorded", None, None),
                timeline_step("merged", "done", "merged", Some(1_794_102_547.0), None),
                timeline_step("closed", "done", "closed", Some(1_794_102_548.0), None),
            ],
            events: vec![],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[running_worker_fact()]);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("worker").state, StepState::Unknown);
        assert_eq!(now_step(&steps).unwrap().id, "closed");
        assert_single_bold(&steps);
    }

    #[test]
    fn timeline_pull_names_the_pull_for_a_snapshot_gap() {
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#40".to_string(),
            title: "Land the dashboard fix".to_string(),
            as_of: 1_794_091_436.0,
            steps: vec![timeline_step(
                "pull",
                "done",
                "pull 1779 merged",
                None,
                None,
            )],
            events: vec![],
            truncated: false,
        };
        assert_eq!(timeline_pull(&doc), Some(1779));
        let open = crate::model::TimelineDoc {
            steps: vec![timeline_step("pull", "done", "pull 91 open", None, None)],
            ..doc.clone()
        };
        assert_eq!(timeline_pull(&open), Some(91));
        let missing = crate::model::TimelineDoc {
            steps: vec![timeline_step("pull", "unknown", "no pull yet", None, None)],
            ..doc.clone()
        };
        assert_eq!(timeline_pull(&missing), None);
        let absent = crate::model::TimelineDoc {
            steps: vec![],
            ..doc
        };
        assert_eq!(timeline_pull(&absent), None);
    }

    #[test]
    fn facts_come_only_from_snapshot_rows() {
        let doc: Snapshot = serde_json::from_str(&fixture_text()).expect("fixture deserializes");
        let facts = facts_from_snapshot(&doc, "repo-a", 42).expect("ticket 42 reads");
        assert_eq!(facts.title, "Review the dashboard patch");
        assert_eq!(facts.stage, "in review");
        assert_eq!(facts.round, 2);
        assert_eq!(facts.pull, Some(91));
        assert!(!facts.agents.is_empty());
        assert!(facts_from_snapshot(&doc, "repo-a", 404).is_none());
    }

    /// The server golden through the Rust parser: the committed
    /// builder output (`tui/tests/golden/timeline.json`) parses as
    /// a timeline document and builds one current ladder, so the
    /// two sides can never drift apart.
    #[test]
    fn the_server_golden_builds_one_current_ladder() {
        let text = std::fs::read_to_string(
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/golden/timeline.json"),
        )
        .expect("the golden timeline reads");
        let doc: crate::model::TimelineDoc =
            serde_json::from_str(&text).expect("the golden parses through the Rust parser");
        assert_eq!(doc.ref_, "app#7");
        for key in [
            "filed", "ready", "taken", "worker", "pull", "review", "fixes", "checks", "approved",
            "merged", "closed",
        ] {
            assert!(
                doc.steps.iter().any(|row| row.step == key),
                "the golden names {key}"
            );
        }
        // The unrequired UI review step stays hidden from the ladder.
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        assert!(steps.iter().all(|step| step.id != "ui_review"));
        let fixes = steps.iter().find(|step| step.id == "fixes").unwrap();
        assert_eq!(fixes.sub.len(), 2);
        let current = now_step(&steps).unwrap();
        assert_eq!(current.id, "review");
        assert_eq!(timeline_pull(&doc), Some(12));
        assert_single_bold(&steps);
    }

    /// A demoted row keeps no duration: once Merged or Closed is
    /// done, an earlier now, waiting or failed row reads `?`, never
    /// a duration counting up to the request time.
    #[test]
    fn demoted_rows_keep_no_duration() {
        let as_of = 1_794_103_420.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#774".to_string(),
            title: "Merge the serial fix".to_string(),
            as_of,
            steps: vec![
                timeline_step("filed", "done", "open", Some(1_794_073_534.0), None),
                timeline_step(
                    "worker",
                    "failed",
                    "worker lost (timeout)",
                    Some(1_794_088_336.0),
                    None,
                ),
                timeline_step(
                    "review",
                    "waiting",
                    "waiting for review",
                    Some(1_794_090_000.0),
                    None,
                ),
                timeline_step("checks", "now", "0 pending", Some(as_of), None),
                timeline_step(
                    "approved",
                    "waiting",
                    "not approved yet",
                    Some(1_794_091_000.0),
                    None,
                ),
                timeline_step("merged", "done", "merged", Some(1_794_102_547.0), None),
                timeline_step("closed", "done", "closed", Some(1_794_102_548.0), None),
            ],
            events: vec![],
            truncated: false,
        };
        let steps = ladder_from_timeline(&doc, Some(0), &[]);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        for id in ["worker", "review", "checks", "approved"] {
            assert_eq!(by_id(id).state, StepState::Unknown, "{id} demotes");
            assert_eq!(by_id(id).for_dur, "?", "{id} keeps no duration");
        }
        assert_eq!(now_step(&steps).unwrap().id, "closed");
        assert_single_bold(&steps);
    }

    /// A lost worker filled from the snapshot behind a done merge
    /// stays unknown with the server detail: the merge proves the
    /// work is over, so the ladder never reads `Now failed`.
    #[test]
    fn lost_worker_behind_a_done_merge_stays_unknown() {
        let as_of = 1_794_103_420.0;
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "repo-a#774".to_string(),
            title: "Merge the serial fix".to_string(),
            as_of,
            steps: vec![
                timeline_step("worker", "unknown", "no worker recorded", None, None),
                timeline_step("merged", "done", "merged", Some(1_794_102_547.0), None),
                timeline_step("closed", "done", "closed", Some(1_794_102_548.0), None),
            ],
            events: vec![],
            truncated: false,
        };
        let agents = vec![AgentFact {
            role: "worker".to_string(),
            started_at: Some(1_794_088_336.0),
            status: "lost".to_string(),
            activity: "running the checks".to_string(),
            started_by: "loop".to_string(),
        }];
        let steps = ladder_from_timeline(&doc, Some(0), &agents);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("worker").state, StepState::Unknown);
        assert_eq!(by_id("worker").for_dur, "?");
        assert_eq!(by_id("worker").detail, "no worker recorded");
        assert_eq!(now_step(&steps).unwrap().id, "closed");
        assert_single_bold(&steps);
    }

    /// The agent join keys on the full repo spelling or the
    /// project both sides name, never on the bare repo name: `a/x`
    /// and `b/x` share `x` but name different tickets. Agent rows
    /// file under a short or aliased spelling on live data, so the
    /// project both sides carry is the alias map.
    #[test]
    fn agent_rows_join_on_full_spelling_or_project() {
        assert!(same_ticket_repo(
            "owner/repo-b",
            "proj-b",
            "owner/repo-b",
            "proj-b"
        ));
        assert!(!same_ticket_repo("a/x", "proj-a", "b/x", "proj-b"));
        assert!(!same_ticket_repo("a/x", "", "b/x", ""));
        assert!(!same_ticket_repo("", "proj-a", "", "proj-b"));
        assert!(same_ticket_repo(
            "repo-b",
            "proj-b",
            "owner/repo-b",
            "proj-b"
        ));
        assert!(same_ticket_repo(
            "alias-b",
            "proj-b",
            "owner/repo-b",
            "proj-b"
        ));
        // The project carries the join when the repo files
        // elsewhere: the alias may name no repo at all.
        assert!(same_ticket_repo(
            "repo-b",
            "proj-b",
            "owner/repo-c",
            "proj-b"
        ));
        // An aliased agent row joins its ticket through the
        // project, and the popup resolves the ticket's full repo
        // spelling for the fetch.
        let snapshot = Snapshot {
            tickets: Some(crate::model::Section::Data(serde_json::json!([{
                "repo": "owner/repo-b",
                "project": "proj-b",
                "number": 7,
                "title": "Join the spellings",
                "stage": "working",
            }]))),
            agents: Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                repo: Some("alias-b".to_string()),
                project: Some("proj-b".to_string()),
                number: Some(7),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                activity: Some("running the checks".to_string()),
                started_by: Some("loop".to_string()),
                started_at: Some(1_999_000.0),
                ..Default::default()
            }])),
            ..Default::default()
        };
        let facts = facts_from_snapshot(&snapshot, "owner/repo-b", 7).expect("ticket reads");
        assert_eq!(facts.agents.len(), 1, "agents join through the project");
        assert_eq!(
            ticket_repo_for_agent(&snapshot, "alias-b", "proj-b", 7).as_deref(),
            Some("owner/repo-b"),
            "the popup resolves the full spelling"
        );
        assert_eq!(
            ticket_repo_for_agent(&snapshot, "owner/repo-b", "proj-b", 7).as_deref(),
            Some("owner/repo-b"),
            "the full spelling resolves to itself"
        );
        assert!(
            ticket_repo_for_agent(&snapshot, "alias-b", "proj-other", 7).is_none(),
            "a foreign project never resolves"
        );
        // A same-named repo under another owner never joins, even
        // with the same ticket number.
        let foreign = Snapshot {
            tickets: Some(crate::model::Section::Data(serde_json::json!([{
                "repo": "owner/repo-b",
                "project": "proj-b",
                "number": 7,
                "title": "Join the spellings",
                "stage": "working",
            }]))),
            agents: Some(crate::model::Section::Data(vec![crate::model::AgentRow {
                repo: Some("other/repo-b".to_string()),
                project: Some("proj-other".to_string()),
                number: Some(7),
                role: Some("worker".to_string()),
                status: Some("running".to_string()),
                activity: Some("running the checks".to_string()),
                started_by: Some("loop".to_string()),
                started_at: Some(1_999_000.0),
                ..Default::default()
            }])),
            ..Default::default()
        };
        let facts = facts_from_snapshot(&foreign, "owner/repo-b", 7).expect("ticket reads");
        assert!(
            facts.agents.is_empty(),
            "a same-named foreign repo never joins"
        );
    }

    /// A working ticket with no joined agent row reads unknown,
    /// never done: no row joined, so nothing proves the run.
    #[test]
    fn working_without_a_joined_row_stays_unknown() {
        let facts = TicketFacts {
            title: "Work the patch".to_string(),
            project: "proj-a".to_string(),
            repo: "repo-a".to_string(),
            number: 41,
            stage: "working".to_string(),
            ..Default::default()
        };
        let steps = ladder_from_facts(&facts, 1_794_091_436.0);
        let by_id = |id: &str| steps.iter().find(|step| step.id == id).unwrap();
        assert_eq!(by_id("worker").state, StepState::Unknown);
        assert_eq!(by_id("worker").detail, "worker not seen");
        assert_eq!(by_id("worker").for_dur, "?");
        // Past the queue with no row the run is still history.
        let mut past = facts.clone();
        past.stage = "in review".to_string();
        let steps = ladder_from_facts(&past, 1_794_091_436.0);
        let worker = steps.iter().find(|step| step.id == "worker").unwrap();
        assert_eq!(worker.state, StepState::Done);
        assert_eq!(worker.detail, "worker finished");
    }

    /// The timeline-only fallback: a ticket outside the snapshot
    /// still reads when the timeline answered.
    #[test]
    fn facts_for_log_falls_back_to_the_timeline() {
        let snapshot = Snapshot {
            tickets: Some(crate::model::Section::Data(serde_json::json!([]))),
            ..Default::default()
        };
        let doc = crate::model::TimelineDoc {
            schema: 1,
            ref_: "other#7".to_string(),
            title: "A ticket outside".to_string(),
            as_of: 1_794_091_436.0,
            steps: vec![timeline_step(
                "filed",
                "done",
                "open",
                Some(1_794_086_336.0),
                None,
            )],
            events: vec![],
            truncated: false,
        };
        let facts = facts_for_log(&snapshot, "other", 7, Some(&doc)).expect("timeline falls back");
        assert_eq!(facts.title, "A ticket outside");
        assert_eq!(facts.project, "?");
        assert!(facts_for_log(&snapshot, "other", 7, None).is_none());
    }

    fn fixture_text() -> String {
        std::fs::read_to_string(
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .join("docs/assets/dashboard-fixture.json"),
        )
        .expect("fixture reads")
    }
}
