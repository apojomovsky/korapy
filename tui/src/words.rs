//! The words module: the one table of screen words.
//!
//! Reused from the web's words table where a word exists there
//! (`src/korapy/web/next/words.js`): agent statuses, stages,
//! needs-you kinds, plus the Home and shell sentences. TUI-only
//! words (`following`, `paused, G to follow`, `terminal too small`)
//! live here and nowhere else. No screen text is built anywhere
//! else, so a wording change lands in one place.

/// Agent statuses, printed beside their glyph, never computed here.
pub const AGENT_STATUSES: [(&str, &str); 5] = [
    ("running", "output within the quiet threshold"),
    ("quiet", "no output for a while, still present"),
    ("lost", "process gone, no exit recorded"),
    ("failed", "exited with an error or timed out"),
    ("ended", "exited cleanly"),
];

/// Board stages, in pipeline order.
pub const STAGES: [&str; 7] = [
    "queued",
    "blocked",
    "working",
    "in review",
    "fixing",
    "shipping",
    "merged",
];

/// Needs-you kinds in title words, derived exactly as the web's
/// `kindTitle` derives them.
pub const NEEDS_YOU_KINDS: [(&str, &str); 7] = [
    ("decision", "Decision"),
    ("agent-lost", "Agent lost"),
    ("agent-failed", "Agent failed"),
    ("stuck", "Stuck"),
    ("ci-failed", "CI failed"),
    ("limit-blocked", "Limit blocked"),
    ("doctor", "Doctor"),
];

/// The merge-refusal kind key, owned by the snapshot `attention`
/// panel (`merge_refusals` rows, schema 16): the brief kind is
/// `merge-refused` on the server, and Home lists these rows under
/// the same key. Kept out of `NEEDS_YOU_KINDS` (the web's table
/// carries no such kind) so the web-words pin still holds.
pub const MERGE_REFUSED_KIND: &str = "merge-refused";
/// The merge-refusal kind title on Home: the title words for the
/// refusal key, the way `kind_title` titles needs-you kinds.
pub const MERGE_REFUSED_TITLE: &str = "Merge refused";
/// The merge-refusals block heading stem on Home.
pub const MERGE_REFUSALS_TITLE: &str = "Merge refusals";
/// The merge-refusals block heading with its count.
pub fn merge_refusals_heading(count: usize) -> String {
    format!("{MERGE_REFUSALS_TITLE} ({count})")
}
/// The merge-refusal row title: the refusing gate row with the
/// refusal count beside it, so both layouts name how often the
/// gate has refused.
pub fn merge_refusal_title(reason: &str, count: Option<i64>) -> String {
    match count {
        Some(n) if n > 1 => format!("{reason} ({n} refusals)"),
        Some(1) => format!("{reason} (1 refusal)"),
        _ => reason.to_string(),
    }
}

/// The empty-list sentence plus the rest of the verdict sentence.
pub const NOTHING_NEEDS_YOU: &str = "Nothing needs you.";
/// The chip line words.
pub const LOOP_RUNNING_PREFIX: &str = "Loop running, next pass in ";
/// The running loop text when the next pass is due now.
pub const LOOP_RUNNING_DUE_NOW: &str = "Loop running, next pass due now";
pub const LOOP_PAUSED: &str = "Loop paused";
/// The frozen loop text: frozen wins over paused everywhere (a freeze
/// holds the pause as fallback), so both the title chip and the
/// status bar name it. The chip line skips the server's verbatim
/// `limits.verdict` loop texts while either shows.
pub const LOOP_FROZEN: &str = "Loop frozen";

/// The one loop wording both the title chip and the status bar read,
/// so a frozen loop never reads two ways on one screen. Frozen wins
/// over paused (a freeze holds the pause as fallback), else the plan
/// countdown in whole minutes (`LOOP_RUNNING_DUE_NOW` when the wait
/// is at or past zero), else no loop text.
pub fn loop_text(snapshot: &crate::model::Snapshot) -> Option<String> {
    // Frozen wins over paused across both records: a freeze holds
    // the pause as fallback, so any frozen reading beats any paused
    // one, whichever record names it.
    let holds_frozen = snapshot
        .holds
        .as_ref()
        .is_some_and(|holds| holds.loop_state.frozen == Some(true));
    let drive_frozen = snapshot.drive.as_ref().is_some_and(|drive| {
        matches!(
            drive,
            crate::model::Section::Data(value)
                if value.get("frozen").and_then(|v| v.as_bool()) == Some(true)
        )
    });
    if holds_frozen || drive_frozen {
        return Some(LOOP_FROZEN.to_string());
    }
    let holds_paused = snapshot
        .holds
        .as_ref()
        .is_some_and(|holds| holds.loop_state.paused == Some(true));
    let drive_paused = snapshot.drive.as_ref().is_some_and(|drive| {
        matches!(
            drive,
            crate::model::Section::Data(value)
                if value.get("paused").and_then(|v| v.as_bool()) == Some(true)
        )
    });
    if holds_paused || drive_paused {
        return Some(LOOP_PAUSED.to_string());
    }
    if let Some(plan) = snapshot.plan.as_ref() {
        if let Some(next_s) = plan.next_pass_in_s {
            if next_s.is_finite() {
                if next_s <= 0.0 {
                    return Some(LOOP_RUNNING_DUE_NOW.to_string());
                }
                let mins = (next_s / 60.0).round().max(1.0) as u64;
                return Some(format!("{LOOP_RUNNING_PREFIX}{mins} min"));
            }
        }
    }
    None
}
/// Freshness words.
pub const DATA_AS_OF: &str = "data as of ";
/// The down-state sentence.
pub const CANNOT_REACH: &str = "Cannot reach the server; showing data from ";
/// The cold down-state stem: no snapshot yet, so the header names
/// the address it is trying and the poll interval before the next
/// try. The address rides through `render::clean` at the call site,
/// never raw.
pub const CANNOT_REACH_AT: &str = "Cannot reach the server at";
/// The cold down-state body: one line saying what to do. Names no
/// host, only the local server and its tunnel.
pub const TUNNEL_HINT: &str = "Is the dashboard server running, or the SSH tunnel up?";
/// The age word before any read.
pub const NEVER: &str = "never";
/// The no-snapshot-yet screen state (design 2.4).
pub const NO_SNAPSHOT_YET: &str = "no snapshot yet";
/// The move word for the generated `j/k` hint-bar pair.
pub const MOVE_WORD: &str = "move";
/// The hint-bar words: the movement set. Search and the command
/// line live in the help overlay and on the prompt row instead.
/// Home quits on `q`, so the bar says quit, not back.
pub const BACK_WORD: &str = "quit";
/// The hint-bar word for opening the full-screen agent view, and for
/// Enter on a needs-you row that jumps to its agent row first.
pub const OPEN_WORD: &str = "open";
/// The hint-bar word for opening the needs-you popup: Enter on
/// an item with no agent row shows the ticket there, never a jump.
pub const DETAILS_WORD: &str = "details";
/// The hint-bar word for Enter on a limit item: it parks focus on the
/// Limits pane that shows the item's sentence.
pub const LIMITS_WORD: &str = "limits";
/// The hint-bar word for the yank key: it copies the shown ticket URL
/// (through tmux inside tmux, else an OSC 52 sequence) and flashes
/// the outcome on the prompt row.
pub const YANK_WORD: &str = "yank";
pub const PANES_WORD: &str = "panes";
pub const FOLD_WORD: &str = "fold";
pub const FOLLOW_WORD: &str = "follow";
/// The hint-bar word for the open peek pane: `p` closes it now.
pub const PEEK_WORD: &str = "peek";
/// The hint-bar word for Esc on the open peek pane: Esc only moves
/// focus back to the list, so the bar names the way back, never a
/// close. The agent view's Esc really closes, and keeps `close`.
pub const BACK_TO_LIST_WORD: &str = "back to list";

/// The pre-first-success footer: the sentence plus the address the
/// TUI is trying (design 2.4).
pub fn waiting_line(addr: &str) -> String {
    format!("{NO_SNAPSHOT_YET} (trying {addr})")
}

/// The under-40x12 screen, with the real size (design section 5).
pub fn too_small_line(width: u16, height: u16) -> String {
    format!("{TERMINAL_TOO_SMALL}: needs 40x12, has {width}x{height}")
}

/// The as-of age phrase (`40 s ago`).
pub fn age_old(age_s: u64) -> String {
    format!("{age_s} s ago")
}

/// The one age-bucket rule (seconds to a value plus its unit):
/// the spaced stale-refusal noun, the compact saved-copy label and
/// the table AGE column all read this, so retuning a bucket moves
/// every label together. The `48`-hour day bound keeps the web's
/// quirk: 24h-47h reads hours and the day bucket starts at `2 d`,
/// so `1 d` never renders.
pub fn age_bucket(age_s: u64) -> (u64, &'static str) {
    if age_s < 60 {
        return (age_s, AGE_SECONDS);
    }
    if age_s / 60 < 60 {
        return (age_s / 60, AGE_MINUTES);
    }
    if age_s / 3600 < 48 {
        return (age_s / 3600, AGE_HOURS);
    }
    (age_s / 86_400, AGE_DAYS)
}

/// An age noun without `ago` (`40 s`, `5 m`, `2 h`, `28 d`): the
/// stale-data refusal reads `data is ... old`, so the phrase must
/// never carry `ago`. The buckets come from [`age_bucket`]; only
/// the spaced shape lives here.
pub fn age_noun(age_s: u64) -> String {
    let (value, unit) = age_bucket(age_s);
    format!("{value} {unit}")
}

/// The kept-query word when a `/` query matches nothing.
pub const NO_MATCHES: &str = "no matches";

/// The `/` prompt while the search box edits.
pub fn search_line(query: &str) -> String {
    format!("/{query}")
}

/// The kept `/` query with its match position (`/q (2/5)`), the
/// position counting from one like the screen rows do.
pub fn search_kept_line(query: &str, current: usize, total: usize) -> String {
    format!("/{query} ({}/{total})", current + 1)
}

/// The kept `/` query with no hits.
pub fn search_no_match_line(query: &str) -> String {
    format!("/{query} ({NO_MATCHES})")
}

/// The `:` prompt while the command line edits.
pub fn command_line(buffer: &str) -> String {
    format!(":{buffer}")
}

/// A go-to query with no match, while editing and after submit:
/// one short feedback line instead of silence.
pub fn no_command_match_line(buffer: &str) -> String {
    format!(
        ":{} ({NO_MATCHES})",
        buffer.strip_prefix(':').unwrap_or(buffer)
    )
}

/// One go-to candidate row above the `:` line: the ticket ref and
/// the agent id it selects.
pub fn goto_candidate_line(reference: &str, id: &str) -> String {
    format!("{reference} {id}")
}

/// The host fallback when the snapshot names none.
pub const UNKNOWN_HOST: &str = "unknown host";
/// The skeleton screen title, pinned by the T1 snapshots.
pub const SKELETON_TITLE: &str = "korapy-tui skeleton";
/// Pane titles (T2 owns the rows; the skeleton shows titles only).
pub const NEEDS_YOU_TITLE: &str = "Needs you";
pub const AGENTS_TITLE: &str = "Running now";
pub const PEEK_TITLE: &str = "Peek";
/// The Limits pane title (T4 owns the pane; T2 owns the rows above).
pub const LIMITS_TITLE: &str = "Limits";
/// One count for the starts line: a whole sent number, or no line.
/// A fractional or missing count never renders as a guessed whole.
pub fn count_text(value: f64) -> Option<String> {
    if !value.is_finite() || value < 0.0 || value.fract() != 0.0 {
        return None;
    }
    Some(format!("{}", value as u64))
}

/// The starts line from the drive section's own counts (`N of M
/// starts today`): both numbers are server facts, only formatted.
pub fn starts_line(today: &str, max: &str) -> String {
    format!("{today} of {max} starts today")
}
/// The ledger column heads (design 1.1 and 5): the Needs-you,
/// Running-now and Limits tables name their columns in upper case.
/// No screen builds these from pieces; a renamed column lands here.
pub const HEAD_KIND: &str = "KIND";
pub const HEAD_REF: &str = "REF";
pub const HEAD_TITLE: &str = "TITLE";
pub const HEAD_AGE: &str = "AGE";
pub const HEAD_NEXT_STEP: &str = "NEXT STEP";
pub const HEAD_STATUS: &str = "STATUS";
pub const HEAD_ROLE: &str = "ROLE";
pub const HEAD_DOING: &str = "DOING";
pub const HEAD_NAME: &str = "NAME";
pub const HEAD_READING: &str = "READING";
pub const HEAD_NOTE: &str = "NOTE";
/// The empty-age cell: a middle dot (`-` in ASCII, section 4), so an
/// item with no stamp reads as no age, never a guessed one.
pub const EMPTY_AGE: &str = "·";
/// The server's missing-activity word: a row with no activity yet (a
/// just-started agent) carries this instead of a phrase. Screens
/// render it exactly like a missing phrase, never as text.
pub const UNKNOWN_WORD: &str = "unknown";
/// The ledger detail-line labels (design 1.1): `why` and `do` mark
/// the fixed foot-of-table line. The retired one-screen detail view
/// kept its colon labels; the ledger line reads without them, as
/// the section 5 mockups show.
pub const DETAIL_WHY: &str = "why ";
pub const DETAIL_DO: &str = "do ";
/// The decision options label for the Needs-you detail line: the
/// parsed Options block the server sends reads here, ready for the
/// Decision detail line.
pub const OPTIONS_LABEL: &str = "options: ";
/// The recommended-option mark inside the detail-line options.
pub const RECOMMENDED: &str = "recommended";
/// The pipeline-strip separators between the server-sent counts
/// (`|` in ASCII, section 4).
pub fn strip_sep(ascii: bool) -> &'static str {
    if ascii {
        " | "
    } else {
        " │ "
    }
}
/// The `za` fold hint inside the bottom-border fold label.
pub const ZA_TO_UNFOLD: &str = "za to unfold";
/// The bottom-border fold label: the ended glyph beside the folded
/// count plus the unfold key (`-` in ASCII, section 4).
pub fn ended_fold_label(count: usize, ascii: bool) -> String {
    let mark = if ascii { '-' } else { '\u{25cb}' };
    format!("{mark} {}, {ZA_TO_UNFOLD}", ended_line(count))
}
/// The bottom-border scroll counts: rows windowed out below or above
/// the visible window, so no row is dropped silently.
pub fn more_below(count: usize) -> String {
    format!("{count} more below")
}
/// The bottom-border scroll count for rows windowed out above.
pub fn more_above(count: usize) -> String {
    format!("{count} more above")
}
/// The bottom-border scroll counts when rows hide on both sides of
/// the window: both counts ride one label, so neither side drops
/// silently.
pub fn more_above_below(above: usize, below: usize) -> String {
    format!("{above} above, {below} below")
}
/// The one-line hidden-rows marker for a T2 list footer: `+N more`
/// naming every hidden row in one short line, so a windowed list
/// names its hidden rows even where the bottom border already
/// carries the fold label. The count covers windowed-out rows plus
/// folded-ended rows, so the folded line reads as hidden too.
pub fn more_hidden(count: usize) -> String {
    format!("+{count} more")
}
/// The empty-fleet next-start list head in Running now (design 1.1):
/// an empty fleet still names what comes next from `plan.next`.
pub const NEXT_STARTS: &str = "Next starts";
/// The Limits card labels, one per metered card (T4 owns the lines).
pub const CARD_PROVIDER: &str = "provider";
/// The Limits card labels, one per metered card (T4 owns the lines).
pub const CARD_GITHUB: &str = "github";
/// The Limits card labels, one per metered card (T4 owns the lines).
pub const CARD_SLOTS: &str = "slots";
/// The Limits card labels, one per metered card (T4 owns the lines).
pub const CARD_DISK: &str = "disk";
/// The pipeline counts label (T4 owns the counts).
pub const PIPELINE_LABEL: &str = "pipeline";

/// One card data-problem note: an unreadable source reads as its
/// note, never an error and never a guessed number. The header list
/// already carries the `data_problem_line` stem sentence, so the
/// card names only the short `DATA_PROBLEM` word plus the server's
/// detail: one wording and one line per error section.
pub fn data_problem_card_line(_section: &str, error: Option<&str>) -> String {
    match error {
        Some(text) if !text.is_empty() => format!("{DATA_PROBLEM}: {text}"),
        _ => DATA_PROBLEM.to_string(),
    }
}
/// The verdict fallback when the snapshot carries no sentence (the
/// web's `verdictSection` fallback, reused verbatim).
pub const VERDICT_UNAVAILABLE: &str = "The verdict is unavailable.";
/// The age fallback when the snapshot names no timestamp (the web's
/// `formatAge`/`formatDuration` fallback, reused verbatim).
pub const NOT_REPORTED: &str = "not reported";
/// The ticket fallback when a row names no repo and number (the
/// web's `ticketRef` fallback, reused verbatim).
pub const NO_TICKET: &str = "no ticket";
/// The role fallback when a row names none (the web's running-row
/// fallback, reused verbatim).
pub const ROLE_NOT_RECORDED: &str = "role not recorded";
/// The project fallback when a row names no ticket project: an agent
/// on an unknown ticket is never grouped under a guessed name.
pub const NO_PROJECT: &str = "no project";
/// The Agents screen title: the ruled table of every agent.
pub const AGENTS_SCREEN_TITLE: &str = "Agents";
/// The empty Agents screen: no live, lost, failed or ended row reads.
pub const NO_AGENTS_RUNNING: &str = "No agents running.";
/// The hint-bar word for the key opening the Agents screen.
pub const AGENTS_WORD: &str = "agents";
/// The hint-bar word for the key cycling the Agents sort.
pub const SORT_WORD: &str = "sort";
/// The hint-bar word for the keys leaving the Agents screen for Home.
pub const HOME_WORD: &str = "home";
/// The needs-you fallback when the section failed to build (the
/// web's needs-section fallback, reused verbatim).
pub const LIST_FAILED: &str = "The list failed to build.";
/// The running-now fallback when the section failed to build (the
/// web's running-section fallback, reused verbatim).
pub const AGENTS_FAILED: &str = "The agent list failed to build.";
/// The data-problem lead word (the web's `problemNotices` lead).
pub const DATA_PROBLEM: &str = "Data problem";
/// The stale-reading mark (the web's `tightestAllowance` word): a
/// meter whose reading the server marks stale carries it.
pub const OLD_DATA: &str = "old data";

/// The windowless-provider note: the server's stale reason with the
/// recorded failure text beside it (`reader failed: boom`), so a
/// provider whose reader failed names its cause on the Limits table
/// instead of vanishing beside the healthy meters. Either half may
/// be absent; a provider with neither reads as not reported.
pub fn provider_failure_note(reason: Option<&str>, error: Option<&str>) -> String {
    let reason = reason.map(str::trim).filter(|text| !text.is_empty());
    let error = error.map(str::trim).filter(|text| !text.is_empty());
    match (reason, error) {
        (Some(reason), Some(error)) => format!("{reason}: {error}"),
        (Some(reason), None) => reason.to_string(),
        (None, Some(error)) => error.to_string(),
        (None, None) => NOT_REPORTED.to_string(),
    }
}

/// The display word for a snapshot section key in the data-problem
/// line: `needs_you` reads as words, so no raw key with an
/// underscore ever reaches the screen. Any other key prints as
/// itself, mirroring `kind_title`'s unknown-kind fallback.
pub fn section_word(section: &str) -> &str {
    match section {
        "needs_you" => "needs you",
        _ => section,
    }
}

/// One data-problem line per unreadable source behind the verdict
/// and limits cards (the web's `problemNotices` sentence, with the
/// section key mapped through `section_word` so no raw key reaches
/// the screen).
pub fn data_problem_line(section: &str) -> String {
    let word = section_word(section);
    format!("{DATA_PROBLEM}: the {word} section failed to build; its numbers are missing below.")
}

/// The folded ended-rows line: one line for every ended row (`za`
/// unfolds them).
pub fn ended_line(count: usize) -> String {
    if count == 1 {
        "1 ended".to_string()
    } else {
        format!("{count} ended")
    }
}

/// The down line for an age phrase (`never`, `40s`): the age
/// reads the compact words, so an old reading names its scale.
pub fn down_line(age: &str) -> String {
    format!("{CANNOT_REACH}{age}.")
}

/// A compact age in words, mirroring the web's `formatDuration`
/// (`just now`, `40s`, `4m`, `4h`, `4d`): the as-of titles and the
/// failure sentences label their age with this.
pub fn compact_age(age_s: u64) -> String {
    if age_s < 5 {
        return JUST_NOW.to_string();
    }
    let (value, unit) = age_bucket(age_s);
    format!("{value}{unit}")
}

/// The direct-read failure stem: the local snapshot read failed, so
/// the title and footer name what failed and the last-good age
/// instead of presenting old numbers as current.
pub const SNAPSHOT_READ_FAILED: &str = "Snapshot read failed";

/// The direct-read failure line for an age phrase and the failure
/// detail: the detail is the direct reader's first error line, so
/// the screen says plainly what failed and when the kept data last
/// read.
pub fn direct_failed_line(detail: &str, age: &str) -> String {
    format!("{SNAPSHOT_READ_FAILED} ({detail}); showing data from {age}.")
}

/// The cold direct-read failure line: no snapshot yet, so the title
/// names the failure and the live retry countdown instead of an
/// age.
pub fn direct_failed_cold_line(detail: &str, retry_s: u64) -> String {
    format!("{SNAPSHOT_READ_FAILED} ({detail}); retrying in {retry_s} s.")
}
/// The slow-state sentence: the server answered TCP but its reply
/// never arrived, so the footer names the elapsed read beside the
/// last-good age instead of reading unreachable.
pub const SLOW: &str = "Server slow";

/// The slow line for an age phrase and the elapsed read (`6 s`):
/// the age reads the compact words (`40s`), like the down line.
pub fn slow_line(age: &str, elapsed_s: u64) -> String {
    format!("{SLOW} ({elapsed_s} s); showing data from {age}.")
}

/// The cold slow line: no snapshot yet, so the header names the
/// address, the elapsed read, and the poll interval before the next
/// try. The caller cleans the address first; this only formats.
pub fn slow_at_line(addr: &str, retry_s: u64, elapsed_s: u64) -> String {
    format!("{SLOW} at {addr} ({elapsed_s} s); retrying in {retry_s} s.")
}

/// The read-time suffix when a response took over 2 s (`(read 3 s)`):
/// the TUI shows its own read time in the header, so a slow server
/// reads as slow even on a good poll.
pub fn read_word(read_s: u64) -> String {
    format!("(read {read_s} s)")
}

/// The cold down line: no snapshot yet, so the header names the
/// address and the poll interval (`Cannot reach the server at
/// 127.0.0.1:8420; retrying in 5 s.`). The caller cleans the
/// address first; this only formats.
pub fn cannot_reach_at_line(addr: &str, retry_s: u64) -> String {
    format!("{CANNOT_REACH_AT} {addr}; retrying in {retry_s} s.")
}

/// The answered-but-unreadable stem: the server answered 200 but
/// the body is not a snapshot (or is past the read cap), so every
/// surface names this sentence with the short reason beside the
/// last-good age instead of reading unreachable.
pub const BAD_ANSWER: &str = "The server answered, but the TUI could not read its answer";
/// The longest failure reason a bad-answer line carries: decode
/// errors name paths and offsets without bound, so the line keeps
/// the first capped runes, never the whole dump.
pub const REASON_MAX: usize = 120;

/// The short failure reason for a bad-answer line: the first line
/// of the detail, whitespace-collapsed and capped, so a long decode
/// error reads as its cause beside the age instead of a dump.
pub fn short_reason(detail: &str) -> String {
    let first = detail.lines().next().unwrap_or("").trim();
    let flat = first.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() <= REASON_MAX {
        return flat;
    }
    let kept: String = flat.chars().take(REASON_MAX).collect();
    format!("{kept}..")
}

/// The bad-answer line for an age phrase (`never`, `40s`): the
/// answered-but-unreadable sentence with the short reason beside
/// the last-good age, never the unreachable sentence.
pub fn bad_snapshot_line(age: &str, reason: &str) -> String {
    format!(
        "{BAD_ANSWER}: {}; showing data from {age}.",
        short_reason(reason)
    )
}

/// The cold bad-answer line: no snapshot yet, so the header names
/// the short reason with the address and the poll interval (`The
/// server answered, but the TUI could not read its answer:
/// <reason> at 127.0.0.1:8420; retrying in 5 s.`). The caller
/// cleans the address first; this only formats.
pub fn bad_snapshot_at_line(addr: &str, retry_s: u64, reason: &str) -> String {
    format!(
        "{BAD_ANSWER}: {} at {addr}; retrying in {retry_s} s.",
        short_reason(reason)
    )
}

/// The fresh-stamp age word, mirroring the web's `formatAge` and
/// `formatDuration` return for a stamp within five seconds.
pub const JUST_NOW: &str = "just now";
/// Age units, mirroring the web's `formatAge`/`formatDuration`.
pub const AGE_SECONDS: &str = "s";
pub const AGE_MINUTES: &str = "m";
pub const AGE_HOURS: &str = "h";
pub const AGE_DAYS: &str = "d";
/// The needs-you detail labels.
pub const WHY_LABEL: &str = "why: ";
pub const DO_LABEL: &str = "do: ";
/// The detail view labels: the full title, the ticket ref, the
/// server-sent ticket URL, the dashboard route the snapshot sent
/// for it, the label that puts a decision here, its age, and the
/// one command that answers it.
pub const DETAIL_TITLE_LABEL: &str = "Title: ";
pub const DETAIL_TICKET_LABEL: &str = "Ticket: ";
pub const DETAIL_TICKET_URL_LABEL: &str = "Ticket URL: ";
pub const DETAIL_DASHBOARD_LABEL: &str = "Dashboard: ";
pub const DETAIL_LABEL_LABEL: &str = "Label: ";
pub const DETAIL_AGE_LABEL: &str = "Age: ";
pub const DETAIL_ANSWER_LABEL: &str = "Answer: ";
/// The label that puts a decision item on Needs you, owned by
/// `tracker.NEEDS_DECISION` on the server: a copy
/// `tests/test_tui_contract.py` pins against the server spelling, so
/// the two can never disagree.
pub const NEEDS_DECISION_LABEL: &str = "needs-decision";
/// The detail line when the shown item left the snapshot: the pane's
/// own miss line, mirroring the agent view's unknown-agent line.
pub const NEED_GONE: &str = "this item is no longer listed";
/// The prompt-row flash when `y` finds no URL to copy.
pub const NOTHING_TO_YANK: &str = "nothing to yank: this item names no link";
/// The Decision popup's discuss row text (the `d` key).
pub const DISCUSS_IT: &str = "Discuss it";
/// The Decision popup's own-answer row text (the `o` key).
pub const OWN_ANSWER: &str = "My own answer";
/// The confirm line after picking an option: `Enter` sends through
/// `korapy answer`, `m` opens the note box, `Esc` steps back to the
/// rows. A note rides along visibly (`+ note`), sent as the pick
/// plus `-m`.
pub fn answer_confirm_line(reference: &str, number: usize, note: Option<&str>) -> String {
    // A note rides along visibly: the line echoes its first line
    // like the typed-text confirm does, so the send names its
    // words.
    match note.filter(|text| !text.trim().is_empty()) {
        Some(text) => match confirm_echo(text.lines().next().unwrap_or("")) {
            Some(echo) => format!(
                "Answer {reference} with option {number} + note {echo}? Enter send, m edit note, Esc back"
            ),
            None => format!(
                "Answer {reference} with option {number} + note? Enter send, m edit note, Esc back"
            ),
        },
        None => {
            format!("Answer {reference} with option {number}? Enter send, m note, Esc back")
        }
    }
}
/// The confirm line before sending a typed answer: it echoes the
/// first line of the text being sent, so the send names its words.
pub fn answer_send_confirm_line(reference: &str, first: &str) -> String {
    match confirm_echo(first) {
        Some(echo) => format!("Send answer on {reference} {echo}? Enter send, Esc back"),
        None => format!("Send answer on {reference}? Enter send, Esc back"),
    }
}
/// The confirm line before sending a discuss question: it echoes
/// the first line of the question, so the send names its words.
pub fn question_send_confirm_line(reference: &str, first: &str) -> String {
    match confirm_echo(first) {
        Some(echo) => format!("Send question on {reference} {echo}? Enter send, Esc back"),
        None => format!("Send question on {reference}? Enter send, Esc back"),
    }
}
/// The quoted first line for a typed-text confirm line: cleaned and
/// capped, so a long draft reads as its head and hostile text reads
/// plain. `None` when the box holds no words.
fn confirm_echo(first: &str) -> Option<String> {
    let first = crate::render::clean(first.lines().next().unwrap_or(""));
    let first = first.trim();
    if first.is_empty() {
        return None;
    }
    let head: String = first.chars().take(48).collect();
    Some(format!("\"{head}\""))
}
/// The toast once the ticket posts an option answer.
pub fn toast_answered_option(reference: &str, number: usize) -> String {
    format!("answered {reference} with option {number}")
}
/// The toast once a typed answer posts.
pub fn toast_answered_text(reference: &str) -> String {
    format!("answered {reference}")
}
/// The toast once a discuss question posts (the label stays, so the
/// ticket still waits).
pub fn toast_asked(reference: &str) -> String {
    format!("asked on {reference}, still waiting")
}
/// The cause inside a failed-send toast: the exit code plus the
/// command's own first error line when one reads, so the toast
/// names why the send failed, not only that the draft survived.
/// The exit code never drops out of the line.
pub fn failure_cause(code: i32, reason: &str) -> String {
    let reason = reason.trim();
    if reason.is_empty() {
        format!("exit {code}")
    } else {
        format!("exit {code}: {reason}")
    }
}

/// The toast when the answer run exits nonzero: the exit code plus
/// the command's own first error line when one reads.
pub fn toast_answer_failed(code: i32, reason: &str) -> String {
    format!("answer failed: {}", failure_cause(code, reason))
}
/// The toast when the nudge cannot be delivered: the answer stands
/// and the loop picks it up on the next pass.
pub const POSTED_NEXT_PASS: &str = "posted, the agent will pick it up on the next pass";
/// The toast when the nudge lands on the waiting agent.
pub const POSTED_NUDGED: &str = "posted, agent nudged";
/// The draft line when opening a Decision restores kept text.
pub const DRAFT_RESTORED: &str = "draft restored";
/// The toast when a send fails and the typed text is kept: it names
/// the cause in words (the exit code rides along), so the toast
/// says what failed, not only that the draft survived.
pub fn draft_kept_cause(cause: &str) -> String {
    format!("failed, draft kept ({cause})")
}
/// The toast when a send fails and the kept draft never landed: the
/// same cause in words, so the screen never promises words it lost.
pub fn draft_not_kept_cause(cause: &str) -> String {
    format!("failed, draft not kept ({cause})")
}
/// Correct a kept-draft toast after its save failed: the corrected
/// text when the toast is the kept promise, else `None`, so a later
/// toast (or an already corrected one) never rewinds to an older
/// failure.
pub fn correct_unsaved_draft(message: &str) -> Option<String> {
    let cause = message
        .strip_prefix("failed, draft kept (")?
        .strip_suffix(')')?;
    Some(draft_not_kept_cause(cause))
}
/// The pinned line while a post is in flight: the send happened on
/// a worker thread, so the screen says it is sending instead of
/// sitting on the old confirm line.
pub const ANSWER_SENDING: &str = "sending...";
/// The words when the ref's repository has no configured tracker
/// and the write is refused: nothing is silent, and `y` copies the
/// URL so the maintainer can open the ticket.
pub const CANNOT_ANSWER_HERE: &str = "cannot answer from here: open the ticket";
/// The same refusal with the cause in words: the ticket action
/// stays first and the exit code with the command's first error
/// line rides after it, so a refused post on a project-less
/// decision never loses why it failed, and a long cause trims the
/// reason tail instead of cutting the `open the ticket` close.
/// The cause arrives cleaned and capped from the failure fold, like
/// the other failure toast.
pub fn cannot_answer_here_cause(cause: &str) -> String {
    format!("{CANNOT_ANSWER_HERE} ({cause})")
}
/// Whether a toast is the cannot-answer refusal, bare or carrying
/// its cause: `y` yanks the ticket URL while either still shows.
pub fn is_cannot_answer_here(message: &str) -> bool {
    message == CANNOT_ANSWER_HERE
        || (message.starts_with(CANNOT_ANSWER_HERE) && message.ends_with(')'))
}
/// The watcher line when the decision names a live agent row: the
/// loop resumes the agent once the label leaves.
pub const WATCH_LOOP: &str = "the loop resumes the agent";
/// The watcher line when the decision's project is configured but
/// no agent row runs on it: a coordinator reads the answer.
pub const WATCH_COORD: &str = "a coordinator reads it";
/// The watcher line when the decision's repository has no
/// configured project: nothing on this host watches the answer.
pub const WATCH_NONE: &str = "nothing watches this repository";
/// The risky-label confirm title: the verb's `--confirm` reason,
/// printed before any send is even built.
pub fn risky_confirm_title(labels: &str) -> String {
    format!("needs --confirm: carries {labels}")
}
/// The risky-label confirm body: why the dashboard never sends
/// `--confirm` on its own.
pub const RISKY_CONFIRM_BODY: &str = "run korapy answer --confirm elsewhere; Enter never sends it";
/// The text-box hint while typing a discuss question or an answer.
pub const ANSWER_BOX_HINT: &str = "Enter confirm Esc keep draft Alt-Enter newline";
/// The text-box hint while typing a note on a picked option: `Enter`
/// keeps the note on the confirm line (nothing sends from the box).
pub const NOTE_BOX_HINT: &str = "Enter keep Esc back Alt-Enter newline";
/// The note-box title for a picked option.
pub fn note_title(number: usize) -> String {
    format!("Note on option {number}")
}
/// The discuss box title.
pub const DISCUSS_TITLE: &str = "Discuss it: ask a question";
/// The own-answer box title.
pub const OWN_TITLE: &str = "My own answer";
/// The dead-server refusal: names why and when the data was taken.
/// The age reads the compact words (`40s`, `3d`), never raw
/// seconds, so an old reading names its scale at a glance.
pub fn answer_refused_down(age_s: u64) -> String {
    format!(
        "not answering: server down, showing data from {}",
        compact_age(age_s)
    )
}
/// The failed-direct-read refusal: names what failed (the one
/// `failure_reason` text) with the last-good age, never a server,
/// because the fleet path holds no server to be down.
pub fn answer_refused_direct(detail: &str, age_s: u64) -> String {
    format!(
        "not answering: snapshot read failed ({}), showing data from {}",
        detail,
        compact_age(age_s)
    )
}
/// The bad-answer refusal: the server answered but the data is
/// not a snapshot, so the send refuses with the short reason and
/// the data age named.
pub fn answer_refused_bad_snapshot(age_s: u64, reason: &str) -> String {
    format!(
        "not answering: unreadable answer ({}), showing data from {}",
        short_reason(reason),
        compact_age(age_s)
    )
}
/// The stale-data refusal: live footer, but the data is older than
/// the answer bound. The age is seconds, rendered as a noun (`40 s`,
/// `28 d`), never with `ago`.
pub fn answer_refused_stale(age_s: u64) -> String {
    format!(
        "not answering: data is {} old, refetch first",
        age_noun(age_s)
    )
}

/// Split a ticket ref into its repo and number (`owner/repo#N`)
/// on the last `#`: the shape `korapy answer` takes. `None` when
/// the ref names no ticket: a doctor finding names a tool, not a
/// ticket, and an empty or numberless ref answers nothing.
pub fn ticket_parts(reference: &str) -> Option<(&str, u64)> {
    let (repo, number) = reference.rsplit_once('#')?;
    if repo.is_empty() {
        return None;
    }
    Some((repo, number.parse::<u64>().ok()?))
}

/// The gate for a server-sent ticket URL: only `http://` and
/// `https://` display or yank. Anything else (empty, a hash route,
/// a tool name, another scheme) reads as no ticket URL, and the
/// caller falls back to the dashboard route. The text rides
/// through `render::clean` at the call site, never raw.
pub fn ticket_url(url: &str) -> Option<&str> {
    if url.starts_with("http://") || url.starts_with("https://") {
        Some(url)
    } else {
        None
    }
}

/// Bracket the host of an `--addr` base for a URL: a bare IPv6 host
/// (`::1:8420`) becomes `[::1]:8420`, every other shape (already
/// bracketed, IPv4, names) rides through unchanged.
fn bracket_host(addr: &str) -> String {
    if addr.starts_with('[') {
        return addr.to_string();
    }
    match addr.rsplit_once(':') {
        Some((host, port)) if host.contains(':') => format!("[{host}]:{port}"),
        _ => addr.to_string(),
    }
}

/// The dashboard URL for a snapshot route: the server address the
/// TUI polls as the base plus the route the snapshot sent
/// (`http://<addr>/#/t/repo/38`). The TUI never builds forge URLs
/// itself: until the server sends a real ticket URL, the dashboard
/// address is the only URL it can show or yank.
pub fn dashboard_url(addr: &str, route: &str) -> String {
    let route = route.strip_prefix('/').unwrap_or(route);
    format!("http://{}/{route}", bracket_host(addr))
}

/// The prompt-row word after `y` copies through tmux's buffer.
/// Only when `tmux load-buffer -w -` exited 0 with `set-clipboard`
/// not off: an OSC 52 write is never a verified copy.
pub const COPIED_THROUGH_TMUX: &str = "copied through tmux";
/// The prompt-row word after an OSC 52 write goes out: a send,
/// never a verified copy. The terminal may ignore the sequence.
/// Terse so the whole status line fits in 80 columns.
pub const SENT_TO_TERMINAL: &str = "sent, unverified";
/// Why a tmux route gave up without answering: the server never
/// replied before the deadline, so the child was killed.
pub const TMUX_DID_NOT_ANSWER: &str = "tmux did not answer";
/// The short tmux-leg reason inside the combined send line: terse
/// so the whole outcome fits in 80 columns with a normal URL. The
/// failed line (nothing sent at all) keeps the long
/// `COPY_TMUX_TOO_OLD` with the 3.2 hint.
pub const TMUX_TOO_OLD_SHORT: &str = "tmux too old";
/// The note after a tmux success whose server reports
/// `set-clipboard off`: the buffer holds the URL but no terminal
/// is told, so the copy reads as unverified.
pub const TMUX_CLIPBOARD_OFF: &str = "clipboard off: unverified";
/// The prompt-row lead when `y` copies nothing.
pub const COPY_FAILED: &str = "copy failed";
/// Why a copy inside tmux copied nothing: the likely cause is a
/// tmux older than 3.2, which does not know the `-w` flag.
pub const COPY_TMUX_TOO_OLD: &str = "tmux is too old: needs 3.2 or newer";
/// Why a copy outside tmux copied nothing.
pub const COPY_NO_ROUTE: &str = "no clipboard route";
/// Why an oversized payload copied nothing: it never reaches a route.
pub const COPY_TOO_LARGE: &str = "not copied: over 100 KB";
/// Why a payload with an ESC byte or control characters copied
/// nothing: it never reaches a route.
pub const COPY_UNSAFE: &str = "not copied: control characters";

/// The prompt-row line after `y` copies a URL: the route word plus
/// the URL itself, so the URL stays visible where the terminal
/// ignores the sequence.
pub fn copied_line(route: &str, url: &str) -> String {
    format!("{route}: {url}")
}

/// The prompt-row line after `y` copies nothing: the lead plus the
/// reason, never a silent success.
pub fn copy_failed_line(reason: &str) -> String {
    format!("{COPY_FAILED}: {reason}")
}

/// The prompt-row line after `y` sends through the terminal: the
/// send word plus the URL itself, so the URL stays visible where
/// the terminal ignores the sequence.
pub fn sent_line(url: &str) -> String {
    copied_line(SENT_TO_TERMINAL, url)
}

/// The prompt-row line after the tmux route fails and the terminal
/// send goes out: the short tmux reason first, then the send word,
/// then the URL. Both steps are named, so a failed tmux copy never
/// reads as verified. The verdict rides ahead of the URL, so the
/// draw layer's tail cut can only ever land in the URL.
pub fn tmux_failed_sent_line(reason: &str, url: &str) -> String {
    format!("{reason}; {SENT_TO_TERMINAL}: {url}")
}

/// The prompt-row line after tmux owns the buffer while the server
/// reports `set-clipboard off`: the tmux word with the off note,
/// then the URL.
pub fn copied_tmux_off_line(url: &str) -> String {
    format!("{COPIED_THROUGH_TMUX} ({TMUX_CLIPBOARD_OFF}): {url}")
}

/// The toast after `y` copies a ticket URL: the acceptance shape
/// `copied ticket URL, 42 chars`, naming the payload length.
pub fn toast_copied_line(url: &str) -> String {
    format!(
        "copied ticket URL, {} chars",
        crate::table::display_width(url)
    )
}

/// The toast after `y` sends without proof: the acceptance shape
/// `copy sent, terminal did not answer`.
pub fn toast_sent_line() -> String {
    "copy sent, terminal did not answer".to_string()
}

/// The toast after `y` copies nothing: the acceptance shape
/// `copy failed: <reason>`.
pub fn toast_failed_line(reason: &str) -> String {
    format!("{COPY_FAILED}: {reason}")
}

/// The short reason inside a `copy failed` toast: terse fragments,
/// never the prompt-row sentences.
pub fn toast_fail_reason(reason: &crate::clipboard::CopyReason) -> &'static str {
    match reason {
        crate::clipboard::CopyReason::TmuxTooOld => "tmux is too old: needs 3.2 or newer",
        crate::clipboard::CopyReason::TmuxNoAnswer => TMUX_DID_NOT_ANSWER,
        crate::clipboard::CopyReason::NoRoute => COPY_NO_ROUTE,
        crate::clipboard::CopyReason::TooLarge => "over 100 KB",
        crate::clipboard::CopyReason::Unsafe => "control characters",
    }
}

/// An age phrase mirroring the web's `formatAge` (`40s ago`).
pub fn age_phrase(secs: u64, unit: &str) -> String {
    format!("{secs}{unit} ago")
}

/// A duration phrase mirroring the web's `formatDuration` (`40s`).
pub fn duration_phrase(secs: u64, unit: &str) -> String {
    format!("{secs}{unit}")
}

/// The guarded refused-for age: no reading, just now, or rounded
/// seconds past the just-now cutoff. Both refusal layouts share
/// this guard and cutoff, so the plain head and the ledger cell
/// never diverge; each call site keeps only its phrase shape.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RefusedFor {
    /// No reading: missing, non-finite or negative.
    Missing,
    /// Under five seconds.
    JustNow,
    /// Rounded seconds at or past the cutoff.
    Secs(u64),
}

/// The one refused-for rule: finite and non-negative seconds round
/// to whole seconds, under five reads just now.
pub fn refused_for(age_s: Option<f64>) -> RefusedFor {
    let Some(secs) = age_s else {
        return RefusedFor::Missing;
    };
    if !secs.is_finite() || secs < 0.0 {
        return RefusedFor::Missing;
    }
    let rounded = secs.round() as u64;
    if rounded < 5 {
        return RefusedFor::JustNow;
    }
    RefusedFor::Secs(rounded)
}

/// The rest of the verdict sentence past its `Nothing needs you.`
/// lead, mirroring the web's
/// `sentence.replace(/^Nothing needs you\.?\s*/, "")`: the lead with
/// or without its dot and any following space goes away, anything
/// else stays verbatim.
pub fn verdict_rest(sentence: &str) -> &str {
    let stem = NOTHING_NEEDS_YOU
        .strip_suffix('.')
        .unwrap_or(NOTHING_NEEDS_YOU);
    let Some(after) = sentence.strip_prefix(stem) else {
        return sentence;
    };
    after.strip_prefix('.').unwrap_or(after).trim_start()
}

/// The API-major refusal line.
pub fn api_mismatch_line(built_api: u32, server_api: u32) -> String {
    format!("this TUI was built for API {built_api}, the server reports API {server_api}")
}

/// The schema-newer warning line.
pub fn schema_newer_line(built_schema: u32, server_schema: u32) -> String {
    format!("schema newer than this TUI (built for schema {built_schema}, server {server_schema})")
}

/// The schema-older warning line.
pub fn schema_older_line(built_schema: u32, server_schema: u32) -> String {
    format!(
        "server schema older than this TUI (built for schema {built_schema}, server {server_schema})"
    )
}
/// The wrong-token sentence, reusing the web's words.
pub const WRONG_TOKEN: &str = "Wrong token: this server answered 401.";
/// TUI-only words, used nowhere on the web.
pub const FOLLOWING: &str = "following";
pub const PEEK_HELD: &str = "paused, G to follow";
/// The word for a peek pane that tracks the selected row while
/// parked off the live tail: the reader scrolled off the top but
/// the pane still follows, so the title names the rows hidden
/// above instead of claiming the hold.
pub const SCROLLED: &str = "scrolled";
/// The peek pane line with no ticket addressed: the web's
/// `NO_TICKET_TEXT` under the pane prefix (T3).
pub const PEEK_NO_TICKET: &str = "Peek: no ticket, no peek";
/// The peek pane line when the held or selected agent has left the
/// snapshot: the web's `UNKNOWN_AGENT_TEXT`, verbatim.
pub const UNKNOWN_AGENT: &str = "this agent is no longer listed";
/// The marker line when the server cut the peek short: the web's
/// tail marker, shown instead of hiding the cut.
pub const PEEK_TRUNCATED: &str = "Older lines are in the session file.";

/// The agent view's peek pane title: `Peek: <activity> (following)`
/// or the paused word. A finished agent reads `ended` instead of the
/// follow word, like the shared peek title: it will never write
/// again. The agent header above already names the ref, role, status,
/// model and stage, so the pane leads with the activity phrase
/// instead of repeating them; a missing activity reads the empty
/// dot, never the raw doing and never the role.
pub fn peek_activity_title(activity: &str, following: bool, ended: bool) -> String {
    let word = if ended {
        PEEK_ENDED
    } else if following {
        FOLLOWING
    } else {
        PEEK_HELD
    };
    format!("Peek: {activity} ({word})")
}
/// The follow word for a finished agent (ended, failed, lost):
/// the peek session is over, so the title says `ended` instead of
/// the following or held word. A finished agent is never followed.
pub const PEEK_ENDED: &str = "ended";

/// The target-naming peek title: `Peek: repo-a#41 worker running
/// model-x (following)` or the paused word. It names where a failed,
/// missed or undocumented peek points; a shown document titles the
/// activity phrase instead (see [`crate::peek`] title). The status
/// word and the model come from the snapshot row and ride along so
/// the title names what the pane shows. A finished agent reads
/// `ended` and drops the following state entirely: neither
/// `following` nor `paused, G to follow` reads for an agent that
/// will never write again (ticket 1775).
pub fn peek_title(
    label: &str,
    following: bool,
    status: Option<&str>,
    model: Option<&str>,
) -> String {
    let mut title = format!("Peek: {label}");
    for fact in [status, model].into_iter().flatten() {
        if !fact.is_empty() {
            title.push(' ');
            title.push_str(fact);
        }
    }
    let word = if matches!(status, Some("ended" | "failed" | "lost")) {
        PEEK_ENDED
    } else if following {
        FOLLOWING
    } else {
        PEEK_HELD
    };
    title.push_str(&format!(" ({word})"));
    title
}

/// The scrolled title for a peek pane that tracks the selected
/// row while parked off the live tail: the exact `following`
/// suffix reads as the scrolled word with the rows hidden above,
/// so `following` shows at the fresh top and with the tail visible
/// while `paused, G to follow` shows only while the pane holds its
/// target off the selection. Any other title (held, ended,
/// failure, no ticket) passes through untouched.
pub fn peek_scrolled_title(title: &str, above: usize) -> String {
    let suffix = format!(" ({FOLLOWING})");
    match title.strip_suffix(&suffix) {
        Some(stem) => format!("{stem} ({SCROLLED}, {above} above)"),
        None => title.to_string(),
    }
}

/// The failure line for a failed peek fetch (T3): a refused host
/// names the refusal, every other failure (a 4xx or 5xx, a timeout)
/// reads the web's `peek unavailable`, never an empty pane.
pub fn peek_failed(label: Option<&str>, misdirected: bool) -> String {
    let detail = if misdirected {
        "server refused the Host"
    } else {
        "peek unavailable"
    };
    match label {
        Some(label) => format!("Peek: {label} ({detail})"),
        None => format!("Peek: {detail}"),
    }
}

/// The unavailable line for a `not-available` peek answer, or a
/// ready answer with zero lines (T3): the web's `NO_SESSION_TEXT`.
pub fn peek_unavailable(label: &str) -> String {
    format!("Peek: {label} (no session to peek)")
}
/// The model fallback when a row names none: the web's `modelName`
/// fallback in `agent.js`, reused verbatim.
pub const MODEL_NOT_RECORDED: &str = "not recorded";

/// Capitalize one word: the web's `capFirst` in `agent.js`, used for
/// the ticket stage. An empty word reads `unknown`, never an empty
/// stage.
pub fn cap_first(word: &str) -> String {
    let mut chars = word.chars();
    match chars.next() {
        Some(first) => format!("{}{}", first.to_uppercase(), chars.as_str()),
        None => "unknown".to_string(),
    }
}

/// The stage text for an agent row: the ticket's stage
/// capitalized, with the round while it counts (`stageText` in
/// `agent.js`: `Working, round 1`). A missing ticket reads no stage
/// at all, so the caller omits the facts row instead.
pub fn stage_text(stage: &str, round: Option<i64>) -> String {
    let base = cap_first(stage);
    match round {
        Some(n) if n >= 1 => format!("{base}, round {n}"),
        _ => base,
    }
}

/// The agent view title: `Agent repo-a#41 worker`, or the agent id
/// when the row names no ticket (the web's pane heading in
/// `agent.js`: `Agent ` plus the ref or the id, beside the role).
pub fn agent_title(ref_or_id: &str, role: &str) -> String {
    format!("Agent {ref_or_id} {role}")
}

/// The agent view facts: the server's status word, the model and the
/// stage text, comma separated (`agent.js` shows Doing, Stage,
/// Running for and Model; the TUI carries the words the review
/// names: status, model, stage, plus the doing line below).
pub fn agent_facts(status: &str, model: &str, stage: Option<&str>) -> String {
    let mut facts = format!("{status}, model {model}");
    if let Some(stage) = stage {
        facts.push_str(&format!(", stage {stage}"));
    }
    facts
}

/// The agent view doing line: the screen-safe `activity` phrase under
/// the doing word, or the empty dot with no reading. The caller
/// passes the already cleaned phrase or the dot for its glyph set.
pub fn doing_line(activity: &str) -> String {
    format!("doing {activity}")
}
pub const TERMINAL_TOO_SMALL: &str = "terminal too small";

/// Words that must never reach the screen: registry and board
/// internals, not what the operator sees.
pub const BANNED: [&str; 7] = [
    "stale",
    "stalled",
    "active",
    "live",
    "unheld",
    "confirmed",
    "claimed",
];

/// The title word for a needs-you kind, mirroring the web. An
/// unknown kind prints as its own key, never an invented word.
pub fn kind_title(kind: &str) -> &str {
    for (key, title) in NEEDS_YOU_KINDS {
        if key == kind {
            return title;
        }
    }
    kind
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    fn web_words() -> String {
        let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .to_path_buf();
        std::fs::read_to_string(root.join("src/korapy/web/next/words.js"))
            .expect("web words table reads")
    }

    #[test]
    fn the_keys_match_the_web_words_table() {
        let web = web_words();
        for (status, _) in AGENT_STATUSES {
            assert!(web.contains(status), "web words lack {status}");
        }
        for stage in STAGES {
            assert!(web.contains(stage), "web words lack {stage}");
        }
        for (kind, _) in NEEDS_YOU_KINDS {
            assert!(web.contains(kind), "web words lack {kind}");
        }
    }

    #[test]
    fn banned_words_stay_off_the_word_table() {
        let table = [
            SKELETON_TITLE,
            NOTHING_NEEDS_YOU,
            LOOP_RUNNING_PREFIX,
            LOOP_RUNNING_DUE_NOW,
            LOOP_PAUSED,
            LOOP_FROZEN,
            DATA_AS_OF,
            CANNOT_REACH,
            SNAPSHOT_READ_FAILED,
            WRONG_TOKEN,
            FOLLOWING,
            PEEK_HELD,
            SCROLLED,
            BACK_TO_LIST_WORD,
            TERMINAL_TOO_SMALL,
            MOVE_WORD,
            LIMITS_TITLE,
            NEEDS_YOU_TITLE,
            AGENTS_TITLE,
            PEEK_TITLE,
            PIPELINE_LABEL,
            HEAD_KIND,
            HEAD_REF,
            HEAD_TITLE,
            HEAD_AGE,
            HEAD_NEXT_STEP,
            HEAD_STATUS,
            HEAD_ROLE,
            HEAD_DOING,
            HEAD_NAME,
            HEAD_READING,
            HEAD_NOTE,
            EMPTY_AGE,
            DETAIL_WHY,
            DETAIL_DO,
            OPTIONS_LABEL,
            RECOMMENDED,
            ZA_TO_UNFOLD,
            NEXT_STARTS,
            NOT_REPORTED,
            DATA_PROBLEM,
            OLD_DATA,
            CARD_PROVIDER,
            CARD_GITHUB,
            CARD_SLOTS,
            CARD_DISK,
            NO_MATCHES,
        ];
        for word in table {
            for banned in BANNED {
                assert!(!word.contains(banned), "{word:?} carries banned {banned:?}");
            }
        }
    }

    #[test]
    fn composed_lines_carry_no_banned_word() {
        let lines = [
            SKELETON_TITLE.to_string(),
            down_line(NEVER),
            down_line("3 s ago"),
            down_line(&compact_age(40)),
            direct_failed_line("exit 3: nothing to report", &compact_age(40)),
            direct_failed_cold_line("korapy not found on PATH", 5),
            waiting_line("127.0.0.1:8420"),
            too_small_line(39, 12),
            age_old(40),
            api_mismatch_line(1, 2),
            schema_newer_line(10, 11),
            schema_older_line(10, 9),
            NEEDS_YOU_TITLE.to_string(),
            AGENTS_TITLE.to_string(),
            PEEK_TITLE.to_string(),
            NO_SNAPSHOT_YET.to_string(),
            UNKNOWN_HOST.to_string(),
            PEEK_NO_TICKET.to_string(),
            UNKNOWN_AGENT.to_string(),
            PEEK_TRUNCATED.to_string(),
            peek_title("repo-a#41 worker", true, Some("running"), Some("model-x")),
            peek_title("repo-a#41 worker", false, None, None),
            peek_scrolled_title("Peek: repo-a#41 worker (following)", 5),
            peek_failed(Some("repo-a#41 worker"), false),
            peek_failed(Some("repo-a#41 worker"), true),
            peek_failed(None, false),
            peek_unavailable("repo-a#41 worker"),
            agent_title("repo-a#41", "worker"),
            agent_facts("running", "model-x", Some("Working, round 1")),
            agent_facts("running", MODEL_NOT_RECORDED, None),
            stage_text("working", Some(1)),
            LIMITS_TITLE.to_string(),
            PIPELINE_LABEL.to_string(),
            starts_line("4", "50"),
            NOT_REPORTED.to_string(),
            DATA_PROBLEM.to_string(),
            CARD_PROVIDER.to_string(),
            CARD_GITHUB.to_string(),
            CARD_SLOTS.to_string(),
            CARD_DISK.to_string(),
            data_problem_card_line("quota", Some("boom")),
            data_problem_card_line("quota", None),
            search_kept_line("worker", 0, 2),
            search_no_match_line("zzz"),
            command_line("41"),
            no_command_match_line("foo"),
            goto_candidate_line("repo-a#41", "agent-a9"),
            NEED_GONE.to_string(),
            NOTHING_TO_YANK.to_string(),
            answer_confirm_line("repo-a#38", 2, None),
            answer_confirm_line("repo-a#38", 2, Some("cheap")),
            answer_send_confirm_line("repo-a#38", "hold on"),
            question_send_confirm_line("repo-a#38", "why not?"),
            NOTE_BOX_HINT.to_string(),
            note_title(2),
            ANSWER_SENDING.to_string(),
            draft_kept_cause("exit 4"),
            toast_answered_option("repo-a#38", 2),
            toast_answered_text("repo-a#38"),
            toast_asked("repo-a#38"),
            toast_answer_failed(3, ""),
            POSTED_NEXT_PASS.to_string(),
            POSTED_NUDGED.to_string(),
            DRAFT_RESTORED.to_string(),
            CANNOT_ANSWER_HERE.to_string(),
            WATCH_LOOP.to_string(),
            WATCH_COORD.to_string(),
            WATCH_NONE.to_string(),
            risky_confirm_title("security"),
            RISKY_CONFIRM_BODY.to_string(),
            ANSWER_BOX_HINT.to_string(),
            answer_refused_down(40),
            answer_refused_stale(360),
            sent_line("#/t/repo-a/38"),
            copied_line(COPIED_THROUGH_TMUX, "#/t/repo-a/38"),
            DETAIL_TICKET_URL_LABEL.to_string(),
            ended_fold_label(1, false),
            ended_fold_label(2, true),
            more_below(1),
            more_above(2),
            format!("{DETAIL_WHY}gone{DETAIL_DO}resume{OPTIONS_LABEL}1) x ({RECOMMENDED})"),
            NEXT_STARTS.to_string(),
            sent_line("https://example.com/repo-a/38"),
            tmux_failed_sent_line(TMUX_TOO_OLD_SHORT, "https://example.com/repo-a/38"),
            tmux_failed_sent_line(TMUX_DID_NOT_ANSWER, "https://example.com/repo-a/38"),
            copied_tmux_off_line("https://example.com/repo-a/38"),
            copy_failed_line(COPY_TMUX_TOO_OLD),
            copy_failed_line(COPY_NO_ROUTE),
            copy_failed_line(TMUX_DID_NOT_ANSWER),
            COPY_TOO_LARGE.to_string(),
            COPY_UNSAFE.to_string(),
            crate::statusbar::waiting_status(7),
            "mouse off".to_string(),
            "quota ok".to_string(),
            "quota provider-a low 88% github 59/60".to_string(),
            "disk state 95% full".to_string(),
            format!("{LOOP_RUNNING_PREFIX}3 min"),
            LOOP_RUNNING_DUE_NOW.to_string(),
            LOOP_PAUSED.to_string(),
            LOOP_FROZEN.to_string(),
            "direct read failed".to_string(),
            "bad answer".to_string(),
            "down".to_string(),
            "slow 6s".to_string(),
            "wrong token".to_string(),
        ];
        for line in lines {
            for banned in BANNED {
                assert!(!line.contains(banned), "{line:?} carries banned {banned:?}");
            }
        }
    }

    #[test]
    fn help_and_hint_lines_carry_no_banned_word() {
        // The `?` overlay and the hint bars are screen text too, so
        // the banned scan covers every help line whole, every help
        // line as the draw layer cuts it at several widths (both
        // glyph sets), and every width-varying hint bar. A cut can
        // only drop tail text, so a banned word on any width would
        // already show on the whole line; the truncated forms pin
        // that no width smuggles one in either.
        use crate::keys::{help_text, hint_text, hint_text_agent};
        use crate::layout::Pane;
        let mut lines: Vec<String> = Vec::new();
        for line in help_text().lines() {
            lines.push(line.to_string());
            for width in [40u16, 60, 80, 120] {
                for ascii in [false, true] {
                    lines.push(crate::render::truncate_line(line, width, ascii));
                }
            }
        }
        for width in [40u16, 60, 79, 80, 120] {
            lines.push(hint_text_agent(width));
            for focus in [Pane::NeedsYou, Pane::Agents, Pane::Peek, Pane::Limits] {
                for enter in [None, Some(DETAILS_WORD), Some(OPEN_WORD), Some(LIMITS_WORD)] {
                    lines.push(hint_text(focus, width, enter));
                }
            }
        }
        assert!(!lines.is_empty(), "the help scan covers real lines");
        for line in lines {
            for banned in BANNED {
                assert!(!line.contains(banned), "{line:?} carries banned {banned:?}");
            }
        }
    }

    #[test]
    fn every_copy_status_line_fits_80_columns_with_its_verdict_intact() {
        // The review's 80-column bar: each outcome with a normal
        // URL fits whole, and the verdict rides ahead of the URL,
        // so a longer URL truncates at the draw layer without ever
        // cutting the verdict words (the full URL already reads in
        // the detail view).
        let url = "https://example.com/repo-a/38";
        let lines = [
            copied_line(COPIED_THROUGH_TMUX, url),
            copied_tmux_off_line(url),
            sent_line(url),
            tmux_failed_sent_line(TMUX_TOO_OLD_SHORT, url),
            tmux_failed_sent_line(TMUX_DID_NOT_ANSWER, url),
            copy_failed_line(COPY_TMUX_TOO_OLD),
            copy_failed_line(COPY_NO_ROUTE),
            copy_failed_line(TMUX_DID_NOT_ANSWER),
            COPY_TOO_LARGE.to_string(),
            COPY_UNSAFE.to_string(),
        ];
        for line in &lines {
            assert!(line.len() <= 80, "{line:?} overruns 80 columns");
        }
        let long = format!("https://example.com/{}", "r".repeat(200));
        for line in [
            copied_line(COPIED_THROUGH_TMUX, &long),
            copied_tmux_off_line(&long),
            sent_line(&long),
            tmux_failed_sent_line(TMUX_TOO_OLD_SHORT, &long),
            tmux_failed_sent_line(TMUX_DID_NOT_ANSWER, &long),
        ] {
            let stem = line
                .strip_suffix(long.as_str())
                .expect("the URL rides last");
            assert!(
                stem.len() < 80,
                "the verdict stem fits on its own, so only the URL can be cut, got {line:?}"
            );
            assert!(
                line.starts_with(stem),
                "the verdict stays at the head, got {line:?}"
            );
        }
    }

    #[test]
    fn the_answer_words_name_the_ref_and_number() {
        assert_eq!(
            answer_confirm_line("repo-a#38", 2, None),
            "Answer repo-a#38 with option 2? Enter send, m note, Esc back"
        );
        assert_eq!(
            answer_confirm_line("repo-a#38", 2, Some("cheap")),
            "Answer repo-a#38 with option 2 + note \"cheap\"? Enter send, m edit note, Esc back"
        );
        assert_eq!(
            answer_confirm_line("repo-a#38", 2, Some("cheap\ncheaper")),
            "Answer repo-a#38 with option 2 + note \"cheap\"? Enter send, m edit note, Esc back"
        );
        assert_eq!(
            answer_confirm_line("repo-a#38", 2, Some("   ")),
            "Answer repo-a#38 with option 2? Enter send, m note, Esc back"
        );
        assert_eq!(
            answer_send_confirm_line("repo-a#38", "hold on"),
            "Send answer on repo-a#38 \"hold on\"? Enter send, Esc back"
        );
        assert_eq!(
            answer_send_confirm_line("repo-a#38", "   "),
            "Send answer on repo-a#38? Enter send, Esc back"
        );
        assert_eq!(
            question_send_confirm_line("repo-a#38", "why not?"),
            "Send question on repo-a#38 \"why not?\"? Enter send, Esc back"
        );
        assert_eq!(
            question_send_confirm_line("repo-a#38", ""),
            "Send question on repo-a#38? Enter send, Esc back"
        );
        assert_eq!(draft_kept_cause("exit 4"), "failed, draft kept (exit 4)");
        assert_eq!(
            cannot_answer_here_cause("exit 4"),
            "cannot answer from here: open the ticket (exit 4)"
        );
        assert_eq!(
            cannot_answer_here_cause("exit 4: tracker unreachable"),
            "cannot answer from here: open the ticket (exit 4: tracker unreachable)"
        );
        // A long cause never cuts the ticket action: the bare
        // sentence stays the head, so the reason tail trims first.
        let long = cannot_answer_here_cause(&format!("exit 4: {}", "e".repeat(120)));
        assert!(
            long.starts_with(CANNOT_ANSWER_HERE),
            "a long cause keeps the ticket action first, got {long:?}"
        );
        assert!(is_cannot_answer_here(CANNOT_ANSWER_HERE));
        assert!(is_cannot_answer_here(&cannot_answer_here_cause("exit 4")));
        assert!(!is_cannot_answer_here("failed, draft kept (exit 4)"));
        assert_eq!(note_title(2), "Note on option 2");
        assert_eq!(ANSWER_SENDING, "sending...");
        assert_eq!(
            toast_answered_option("repo-a#38", 2),
            "answered repo-a#38 with option 2"
        );
        assert_eq!(toast_answered_text("repo-a#38"), "answered repo-a#38");
        assert_eq!(
            toast_asked("repo-a#38"),
            "asked on repo-a#38, still waiting"
        );
        assert_eq!(toast_answer_failed(3, ""), "answer failed: exit 3");
        assert_eq!(
            toast_answer_failed(4, "korapy answer needs an ops root (korapy.toml): no korapy.toml upward"),
            "answer failed: exit 4: korapy answer needs an ops root (korapy.toml): no korapy.toml upward"
        );
        assert_eq!(failure_cause(4, ""), "exit 4");
        assert_eq!(failure_cause(4, "  boom  "), "exit 4: boom");
        assert_eq!(
            risky_confirm_title("security, money"),
            "needs --confirm: carries security, money"
        );
        assert_eq!(
            answer_refused_down(40),
            "not answering: server down, showing data from 40s"
        );
        assert_eq!(
            answer_refused_down(3 * 86_400),
            "not answering: server down, showing data from 3d"
        );
        assert_eq!(
            answer_refused_direct("exit 3: nothing to report", 40),
            "not answering: snapshot read failed (exit 3: nothing to report), showing data from 40s"
        );
        assert_eq!(
            answer_refused_stale(40),
            "not answering: data is 40 s old, refetch first"
        );
        assert_eq!(
            answer_refused_stale(2462229),
            "not answering: data is 28 d old, refetch first"
        );
        assert_eq!(
            sent_line("#/t/repo-a/38"),
            "sent, unverified: #/t/repo-a/38"
        );
        assert_eq!(
            copied_line(COPIED_THROUGH_TMUX, "https://example.com/repo-a/38"),
            "copied through tmux: https://example.com/repo-a/38"
        );
        assert_eq!(
            tmux_failed_sent_line(TMUX_TOO_OLD_SHORT, "https://example.com/repo-a/38"),
            "tmux too old; sent, unverified: https://example.com/repo-a/38"
        );
        assert_eq!(
            tmux_failed_sent_line(TMUX_DID_NOT_ANSWER, "https://example.com/repo-a/38"),
            "tmux did not answer; sent, unverified: https://example.com/repo-a/38"
        );
        assert_eq!(
            copied_tmux_off_line("https://example.com/repo-a/38"),
            "copied through tmux (clipboard off: unverified): https://example.com/repo-a/38"
        );
    }

    #[test]
    fn the_failed_save_corrects_the_kept_promise() {
        // A draft save that never lands must not leave the kept
        // promise on screen: the correction keeps the cause in
        // words, and anything but the kept promise corrects to
        // nothing, so a later toast never rewinds.
        assert_eq!(
            draft_not_kept_cause("exit 3"),
            "failed, draft not kept (exit 3)"
        );
        assert_eq!(
            correct_unsaved_draft(&draft_kept_cause("exit 3")),
            Some(draft_not_kept_cause("exit 3"))
        );
        assert_eq!(
            correct_unsaved_draft(&draft_kept_cause(
                "exit 4: korapy answer needs an ops root (korapy.toml): no korapy.toml upward"
            )),
            Some(draft_not_kept_cause(
                "exit 4: korapy answer needs an ops root (korapy.toml): no korapy.toml upward"
            ))
        );
        assert_eq!(correct_unsaved_draft(&draft_not_kept_cause("exit 3")), None);
        assert_eq!(
            correct_unsaved_draft(&cannot_answer_here_cause("exit 3")),
            None
        );
        assert_eq!(correct_unsaved_draft("posted, agent nudged"), None);
    }

    #[test]
    fn the_copy_failure_lines_name_their_reasons() {
        assert_eq!(
            copy_failed_line(COPY_TMUX_TOO_OLD),
            "copy failed: tmux is too old: needs 3.2 or newer"
        );
        assert_eq!(
            copy_failed_line(COPY_NO_ROUTE),
            "copy failed: no clipboard route"
        );
        assert_eq!(
            copy_failed_line(TMUX_DID_NOT_ANSWER),
            "copy failed: tmux did not answer"
        );
        assert_eq!(COPY_TOO_LARGE, "not copied: over 100 KB");
        assert_eq!(COPY_UNSAFE, "not copied: control characters");
    }

    #[test]
    fn the_ticket_ref_splits_on_the_last_hash() {
        // A hyphenated repo and a nested owner both split on the
        // last `#`, so the answer argv names the right ticket.
        assert_eq!(
            ticket_parts("my-org/my-repo#12"),
            Some(("my-org/my-repo", 12))
        );
        assert_eq!(ticket_parts("org/team/repo#7"), Some(("org/team/repo", 7)));
        assert_eq!(ticket_parts("repo-a#38"), Some(("repo-a", 38)));
    }

    #[test]
    fn the_ticket_ref_refuses_a_non_ticket_ref() {
        // A doctor ref names a tool rather than a ticket: the one
        // caller gates on the returned `Option`, so a non-ticket
        // ref answers nothing instead of a pasted failure.
        for reference in ["deps:example-tool", "", "repo-a#", "repo-a#x", "#38"] {
            assert_eq!(
                ticket_parts(reference),
                None,
                "no ticket parts in {reference:?}"
            );
        }
    }

    #[test]
    fn ticket_parts_names_only_repo_and_number() {
        assert_eq!(ticket_parts("repo-a#38"), Some(("repo-a", 38)));
        assert_eq!(
            ticket_parts("my-org/my-repo#12"),
            Some(("my-org/my-repo", 12))
        );
        assert_eq!(ticket_parts("org/team/repo#7"), Some(("org/team/repo", 7)));
        assert_eq!(ticket_parts("deps:example-tool"), None);
        assert_eq!(ticket_parts(""), None);
        assert_eq!(ticket_parts("repo-a#"), None);
        assert_eq!(ticket_parts("repo-a#x"), None);
        assert_eq!(ticket_parts("#38"), None);
    }

    #[test]
    fn the_dashboard_url_prefixes_the_polled_base() {
        // The default base, a custom one, and both IPv6 spellings:
        // bare hosts gain brackets, the rest rides through.
        assert_eq!(
            dashboard_url("127.0.0.1:8420", "#/t/repo-a/38"),
            "http://127.0.0.1:8420/#/t/repo-a/38"
        );
        assert_eq!(
            dashboard_url("127.0.0.1:9999", "#/t/repo-a/38"),
            "http://127.0.0.1:9999/#/t/repo-a/38"
        );
        assert_eq!(
            dashboard_url("::1:8420", "#/t/repo-a/38"),
            "http://[::1]:8420/#/t/repo-a/38"
        );
        assert_eq!(
            dashboard_url("[::1]:8420", "#/t/repo-a/38"),
            "http://[::1]:8420/#/t/repo-a/38"
        );
        assert_eq!(
            dashboard_url("localhost:8420", "#/limits"),
            "http://localhost:8420/#/limits"
        );
    }

    #[test]
    fn the_ticket_url_gate_keeps_only_http() {
        // The server-sent ticket URL shows and yanks only on an
        // `http(s)` scheme: hash routes, tool names, other schemes
        // and the empty string read as no ticket URL, so the detail
        // and the yank fall back to the dashboard route.
        assert_eq!(
            ticket_url("https://example.com/repo-a/38"),
            Some("https://example.com/repo-a/38")
        );
        assert_eq!(
            ticket_url("http://example.com/repo-a/38"),
            Some("http://example.com/repo-a/38")
        );
        for bad in [
            "",
            "#/t/repo-a/38",
            "deps:example-tool",
            "ftp://example.com/repo-a/38",
            "javascript:alert(1)",
            "HTTP://example.com/repo-a/38",
        ] {
            assert_eq!(ticket_url(bad), None, "{bad:?} reads as no ticket URL");
        }
    }

    #[test]
    fn ledger_labels_fold_scroll_and_separate() {
        assert_eq!(ended_fold_label(1, false), "\u{25cb} 1 ended, za to unfold");
        assert_eq!(ended_fold_label(2, true), "- 2 ended, za to unfold");
        assert_eq!(more_below(1), "1 more below");
        assert_eq!(more_above(2), "2 more above");
        assert_eq!(more_hidden(1), "+1 more");
        assert_eq!(more_hidden(4), "+4 more");
        assert_eq!(strip_sep(false), " \u{2502} ");
        assert_eq!(strip_sep(true), " | ");
    }

    #[test]
    fn t4_starts_counts_format_whole_and_refuse_the_rest() {
        assert_eq!(count_text(4.0).as_deref(), Some("4"));
        assert_eq!(count_text(50.0).as_deref(), Some("50"));
        assert_eq!(count_text(4.5), None);
        assert_eq!(count_text(f64::NAN), None);
        assert_eq!(count_text(-1.0), None);
        assert_eq!(starts_line("4", "50"), "4 of 50 starts today");
    }

    #[test]
    fn t4_card_notes_name_only_the_short_word_and_the_detail() {
        // The stem sentence stays in the header list only, so the
        // card never repeats "failed to build" or "missing below"
        // about itself.
        assert_eq!(
            data_problem_card_line("quota", Some("boom")),
            "Data problem: boom"
        );
        assert_eq!(
            data_problem_card_line("quota", None),
            "Data problem",
            "no detail reads as the bare word"
        );
        assert_eq!(
            data_problem_card_line("quota", Some("")),
            "Data problem",
            "an empty detail adds nothing"
        );
    }

    #[test]
    fn t2_fallbacks_carry_no_banned_word() {
        let table = [
            VERDICT_UNAVAILABLE,
            NOT_REPORTED,
            NO_TICKET,
            ROLE_NOT_RECORDED,
            LIST_FAILED,
            AGENTS_FAILED,
            DATA_PROBLEM,
        ];
        for word in table {
            for banned in BANNED {
                assert!(!word.contains(banned), "{word:?} carries banned {banned:?}");
            }
        }
    }

    #[test]
    fn the_scrolled_title_replaces_only_the_following_suffix() {
        assert_eq!(
            peek_scrolled_title("Peek: repo-a#41 worker (following)", 5),
            "Peek: repo-a#41 worker (scrolled, 5 above)"
        );
        assert_eq!(
            peek_scrolled_title("Peek: repo-a#41 worker (following)", 0),
            "Peek: repo-a#41 worker (scrolled, 0 above)"
        );
        for title in [
            "Peek: repo-a#41 worker (paused, G to follow)",
            "Peek: repo-a#41 worker (scrolled, 5 above)",
            "Peek: no ticket, no peek",
            "Peek: repo-a#41 (peek unavailable)",
            "this agent is no longer listed",
        ] {
            assert_eq!(
                peek_scrolled_title(title, 5),
                title,
                "{title:?} passes through"
            );
        }
    }

    #[test]
    fn t2_composed_lines_read_exactly() {
        assert_eq!(
            data_problem_line("agents"),
            "Data problem: the agents section failed to build; its numbers are missing below."
        );
        assert_eq!(section_word("needs_you"), "needs you");
        assert_eq!(
            data_problem_line("needs_you"),
            "Data problem: the needs you section failed to build; its numbers are missing below."
        );
        assert!(
            !data_problem_line("needs_you").contains("needs_you"),
            "no raw section key reaches the screen"
        );
        assert_eq!(ended_line(1), "1 ended");
        assert_eq!(ended_line(2), "2 ended");
    }

    #[test]
    fn t5_prompt_lines_read_exactly() {
        assert_eq!(search_line("worker"), "/worker");
        assert_eq!(search_kept_line("worker", 1, 5), "/worker (2/5)");
        assert_eq!(search_no_match_line("zzz"), "/zzz (no matches)");
        assert_eq!(command_line("41"), ":41");
        assert_eq!(no_command_match_line("foo"), ":foo (no matches)");
        assert_eq!(
            goto_candidate_line("repo-a#41", "agent-a9"),
            "repo-a#41 agent-a9"
        );
    }

    #[test]
    fn bad_snapshot_lines_name_the_data_not_unreachable() {
        assert_eq!(
            bad_snapshot_line(NEVER, "expected value"),
            "The server answered, but the TUI could not read its answer: expected value; showing data from never."
        );
        assert_eq!(
            bad_snapshot_line(&compact_age(40), "expected value"),
            "The server answered, but the TUI could not read its answer: expected value; showing data from 40s."
        );
        assert_eq!(
            bad_snapshot_at_line("127.0.0.1:8420", 5, "expected value"),
            "The server answered, but the TUI could not read its answer: expected value at 127.0.0.1:8420; retrying in 5 s."
        );
        assert_eq!(
            answer_refused_bad_snapshot(40, "expected value"),
            "not answering: unreadable answer (expected value), showing data from 40s"
        );
        for line in [
            bad_snapshot_line(NEVER, "expected value"),
            bad_snapshot_at_line("127.0.0.1:8420", 5, "expected value"),
            answer_refused_bad_snapshot(40, "expected value"),
        ] {
            assert!(
                !line.contains("Cannot reach") && !line.contains("unreachable"),
                "bad data never reads as unreachable, got {line:?}"
            );
        }
        assert_ne!(
            bad_snapshot_line(&compact_age(40), "expected value"),
            down_line(&compact_age(40))
        );
    }

    #[test]
    fn short_reason_keeps_the_first_capped_line() {
        assert_eq!(short_reason("expected value"), "expected value");
        assert_eq!(short_reason("  spaced   out  "), "spaced out");
        assert_eq!(
            short_reason("first\nsecond"),
            "first",
            "only the first line names the cause"
        );
        let long = format!("{}tail", "e".repeat(REASON_MAX));
        let short = short_reason(&long);
        assert!(
            short.len() < long.len() && short.ends_with(".."),
            "a long reason truncates with a mark, got {short:?}"
        );
    }

    #[test]
    fn slow_lines_name_the_elapsed_time_not_the_address() {
        assert_eq!(
            slow_line(&compact_age(40), 6),
            "Server slow (6 s); showing data from 40s."
        );
        assert_eq!(
            slow_at_line("127.0.0.1:8420", 5, 6),
            "Server slow at 127.0.0.1:8420 (6 s); retrying in 5 s."
        );
        assert_ne!(slow_line(&compact_age(40), 6), down_line(&compact_age(40)));
        assert_eq!(read_word(3), "(read 3 s)");
    }

    #[test]
    fn composed_lines_read_exactly() {
        assert_eq!(
            down_line(NEVER),
            "Cannot reach the server; showing data from never."
        );
        assert_eq!(
            down_line(&compact_age(40)),
            "Cannot reach the server; showing data from 40s."
        );
        assert_eq!(age_old(40), "40 s ago");
        assert_eq!(age_noun(4), "4 s");
        assert_eq!(age_noun(40), "40 s");
        assert_eq!(age_noun(300), "5 m");
        assert_eq!(age_noun(7200), "2 h");
        assert_eq!(age_noun(2462229), "28 d");
        assert_eq!(
            waiting_line("127.0.0.1:8420"),
            "no snapshot yet (trying 127.0.0.1:8420)"
        );
        assert_eq!(
            too_small_line(39, 12),
            "terminal too small: needs 40x12, has 39x12"
        );
        assert_eq!(
            api_mismatch_line(1, 2),
            "this TUI was built for API 1, the server reports API 2"
        );
        assert_eq!(
            schema_newer_line(10, 11),
            "schema newer than this TUI (built for schema 10, server 11)"
        );
        assert_eq!(
            schema_older_line(10, 9),
            "server schema older than this TUI (built for schema 10, server 9)"
        );
        assert_eq!(
            peek_title("repo-a#41 worker", true, Some("running"), Some("model-x")),
            "Peek: repo-a#41 worker running model-x (following)"
        );
        assert_eq!(
            peek_title("repo-a#41 worker", true, None, None),
            "Peek: repo-a#41 worker (following)"
        );
        assert_eq!(
            peek_title("repo-a#41", false, None, None),
            "Peek: repo-a#41 (paused, G to follow)"
        );
        assert_eq!(PEEK_ENDED, "ended");
        // A finished agent is never followed: the title says
        // `ended` and drops the following state entirely, whether
        // the pane tracks or holds (ticket 1775).
        for finished in ["ended", "failed", "lost"] {
            assert_eq!(
                peek_title("repo-a#40 worker", true, Some(finished), Some("model-x")),
                format!("Peek: repo-a#40 worker {finished} model-x (ended)")
            );
            assert_eq!(
                peek_title("repo-a#40 worker", false, Some(finished), None),
                format!("Peek: repo-a#40 worker {finished} (ended)")
            );
        }
        assert_eq!(PEEK_NO_TICKET, "Peek: no ticket, no peek");
        assert_eq!(UNKNOWN_AGENT, "this agent is no longer listed");
        assert_eq!(PEEK_TRUNCATED, "Older lines are in the session file.");
        assert_eq!(
            peek_failed(Some("repo-a#41 worker"), false),
            "Peek: repo-a#41 worker (peek unavailable)"
        );
        assert_eq!(
            peek_failed(Some("repo-a#41 worker"), true),
            "Peek: repo-a#41 worker (server refused the Host)"
        );
        assert_eq!(peek_failed(None, false), "Peek: peek unavailable");
        assert_eq!(
            peek_unavailable("repo-a#41 worker"),
            "Peek: repo-a#41 worker (no session to peek)"
        );
        assert_eq!(cap_first("working"), "Working");
        assert_eq!(cap_first(""), "unknown");
        assert_eq!(stage_text("working", Some(1)), "Working, round 1");
        assert_eq!(stage_text("merged", Some(2)), "Merged, round 2");
        assert_eq!(stage_text("queued", Some(0)), "Queued");
        assert_eq!(stage_text("queued", None), "Queued");
        assert_eq!(agent_title("repo-a#41", "worker"), "Agent repo-a#41 worker");
        assert_eq!(
            agent_facts("running", "model-x", Some("Working, round 1")),
            "running, model model-x, stage Working, round 1"
        );
        assert_eq!(
            agent_facts("running", MODEL_NOT_RECORDED, None),
            "running, model not recorded"
        );
    }

    #[test]
    fn age_bucket_shares_one_rule_across_call_sites() {
        // Ticket 1973: one bucket helper feeds the spaced noun, the
        // compact saved-copy label and the AGE column, so retuning a
        // bucket can never split them. The 24h-47h quirk stays: those
        // ages read hours and the day bucket starts at 2 d.
        assert_eq!(age_bucket(0), (0, AGE_SECONDS));
        assert_eq!(age_bucket(59), (59, AGE_SECONDS));
        assert_eq!(age_bucket(60), (1, AGE_MINUTES));
        assert_eq!(age_bucket(3599), (59, AGE_MINUTES));
        assert_eq!(age_bucket(3600), (1, AGE_HOURS));
        assert_eq!(age_bucket(86_400), (24, AGE_HOURS));
        assert_eq!(age_bucket(172_799), (47, AGE_HOURS));
        assert_eq!(age_bucket(172_800), (2, AGE_DAYS));
        assert_eq!(age_bucket(2_462_229), (28, AGE_DAYS));
        // The spaced and compact labels spell the same bucket.
        for age_s in [
            0, 4, 40, 60, 300, 3600, 7200, 86_400, 172_799, 172_800, 2_462_229,
        ] {
            let (value, unit) = age_bucket(age_s);
            assert_eq!(age_noun(age_s), format!("{value} {unit}"));
            if age_s >= 5 {
                assert_eq!(compact_age(age_s), format!("{value}{unit}"));
            }
        }
    }

    #[test]
    fn the_compact_age_names_every_scale() {
        assert_eq!(compact_age(0), "just now");
        assert_eq!(compact_age(4), "just now");
        assert_eq!(compact_age(40), "40s");
        assert_eq!(compact_age(3600), "1h");
        assert_eq!(compact_age(7 * 24 * 3600), "7d");
    }

    #[test]
    fn the_direct_failure_line_names_the_failure_and_the_last_good_age() {
        // The local fleet reads directly, so a failed direct read
        // names what failed and when the kept data last read, never
        // old numbers as current.
        assert_eq!(
            direct_failed_line("exit 3: nothing to report", "40s"),
            "Snapshot read failed (exit 3: nothing to report); showing data from 40s."
        );
        assert_eq!(SNAPSHOT_READ_FAILED, "Snapshot read failed");
    }

    #[test]
    fn the_direct_failure_cold_line_names_the_retry() {
        // No snapshot yet: the header names the failure and the
        // live retry countdown instead of an age.
        assert_eq!(
            direct_failed_cold_line("korapy not found on PATH", 5),
            "Snapshot read failed (korapy not found on PATH); retrying in 5 s."
        );
    }

    #[test]
    fn the_refused_for_rule_is_one_resolver() {
        assert_eq!(refused_for(None), RefusedFor::Missing);
        assert_eq!(refused_for(Some(f64::NAN)), RefusedFor::Missing);
        assert_eq!(refused_for(Some(f64::INFINITY)), RefusedFor::Missing);
        assert_eq!(refused_for(Some(-1.0)), RefusedFor::Missing);
        assert_eq!(refused_for(Some(0.0)), RefusedFor::JustNow);
        assert_eq!(refused_for(Some(4.4)), RefusedFor::JustNow);
        assert_eq!(refused_for(Some(4.6)), RefusedFor::Secs(5));
        assert_eq!(refused_for(Some(7200.0)), RefusedFor::Secs(7200));
    }
}
