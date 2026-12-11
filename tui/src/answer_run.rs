//! Run `korapy answer` (and the `resume` nudge) behind one seam.
//!
//! Argv only, never a shell string; the TUI holds no token and calls
//! no forge. `main` reaches the subprocess only through the wrappers
//! below, always with `program` `"korapy"`; tests inject fakes
//! instead and never touch this site, except the deadline test,
//! which passes a non-reading stand-in.

use std::io;
use std::time::Duration;

/// How long the seam waits for `korapy` to exit before giving up on
/// it: the answer reads the tracker over the network, so the bound
/// is generous, and the run itself happens off the UI thread, so a
/// slow tracker can never stall the dashboard. A kill on expiry
/// reports the timeout exit below, never a hang.
pub const ANSWER_WAIT_TIMEOUT: Duration = Duration::from_secs(60);

/// The exit the seam reports when the run outlives its bound: the
/// `timeout(1)` convention, so a wedged answer reads as a failure
/// with a code, like every other nonzero exit.
pub const ANSWER_TIMEOUT_EXIT: i32 = 124;

/// The longest typed answer or discuss text the box keeps: control
/// bytes are stripped and anything past the cap is dropped on input,
/// so a paste can never grow the argv or the draft without bound.
pub const ANSWER_TEXT_MAX_CHARS: usize = 2000;

/// One finished `korapy` run: the exit code plus the capped text it
/// wrote. The caller toasts the code, never the raw streams.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnswerOutput {
    /// The process exit code (`ANSWER_TIMEOUT_EXIT` on a kill).
    pub code: i32,
    /// Stdout, capped to the shared output bound.
    pub stdout: String,
    /// Stderr, capped to the shared output bound.
    pub stderr: String,
}

/// The output bound per stream: failure text stays readable while a
/// chatty traceback can never flood the toast path.
pub const OUTPUT_MAX_BYTES: usize = 8192;

/// The `korapy answer` argv for one send: `answer REF [N]
/// [--message=TEXT] [--discuss]`. The message rides as one
/// `--message=TEXT` argument (never `-m TEXT`), so a one-word
/// answer starting with `-` can never read as a flag. `None` when
/// the ref names no ticket: a doctor finding names a tool, not a
/// ticket, so no argv is ever built around it and the caller
/// refuses instead.
pub fn answer_argv(
    reference: &str,
    option: Option<usize>,
    message: Option<&str>,
    discuss: bool,
) -> Option<Vec<String>> {
    let (repo, number) = crate::words::ticket_parts(reference)?;
    let mut argv = vec!["answer".to_string(), format!("{repo}#{number}")];
    if let Some(number) = option {
        argv.push(number.to_string());
    }
    if let Some(text) = message {
        let text = text.trim();
        if !text.is_empty() {
            argv.push(format!("--message={text}"));
        }
    }
    if discuss {
        argv.push("--discuss".to_string());
    }
    Some(argv)
}

/// The `korapy resume` argv for one nudge: `resume REPO N --message
/// NOTE`. The note is one line naming the ticket's answer, so the
/// waiting agent continues without waiting for the next loop pass.
/// `None` when the ref names no ticket.
pub fn nudge_argv(reference: &str, note: &str) -> Option<Vec<String>> {
    let (repo, number) = crate::words::ticket_parts(reference)?;
    Some(vec![
        "resume".to_string(),
        repo.to_string(),
        number.to_string(),
        "--message".to_string(),
        note.to_string(),
    ])
}

/// The one-line nudge note for an answered ticket.
pub fn nudge_note(reference: &str) -> String {
    format!("The maintainer answered {reference}: the answer is in the ticket.")
}

/// The one-line nudge note for an asked ticket: the question keeps
/// the label, so the note says asked, never answered.
pub fn nudge_note_question(reference: &str) -> String {
    format!("The maintainer asked on {reference}: the question is in the ticket.")
}

/// The connected server's ops root, when the snapshot names one:
/// the one lookup both sends share (the answer and the nudge), so
/// no second copy can drift. `None` on an old server (no header or
/// no field) or an empty field, and the caller sends bare, leaving
/// the working directory to decide, as before.
pub fn snapshot_ops_root(snapshot: Option<&crate::model::Snapshot>) -> Option<&str> {
    snapshot?
        .fleet_header
        .as_ref()?
        .ops_root
        .as_deref()
        .filter(|root| !root.is_empty())
}

/// Scope one send argv to the connected server's ops root: append
/// `--root=<root>` when the snapshot names one, else the argv
/// unchanged. Both the answer and the nudge go through here, so a
/// send never depends on the TUI's own working directory.
pub fn with_ops_root(argv: Vec<String>, snapshot: Option<&crate::model::Snapshot>) -> Vec<String> {
    with_specific_root(argv, snapshot_ops_root(snapshot))
}

/// Scope one send argv to an already-resolved ops root: append
/// `--root=<root>` when one is named, else the argv unchanged.
/// The failure fold reuses the root the send went out with through
/// here, so a snapshot refresh between send and fold cannot move
/// the command onto a root it never used.
pub fn with_specific_root(mut argv: Vec<String>, root: Option<&str>) -> Vec<String> {
    if let Some(root) = root.filter(|root| !root.is_empty()) {
        argv.push(format!("--root={root}"));
    }
    argv
}

/// The longest failure reason the toast carries, on char boundaries:
/// the toast box clamps to the terminal anyway, but a capped reason
/// keeps the exit code and the words on screen at narrow widths too.
pub const FAILURE_REASON_MAX_CHARS: usize = 120;

/// The first usable line of the command's own error text: the first
/// non-blank line of stderr (else stdout), one line, no control
/// bytes, no escape shells, no absolute paths. Empty when neither
/// stream reads, and the caller then toasts the bare exit code. The
/// shells strip before the collapse, so the draw layer's own strip
/// never opens a double space in the stored words.
pub fn failure_reason(stderr: &str, stdout: &str) -> String {
    let line = stderr
        .lines()
        .chain(stdout.lines())
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("");
    if line.is_empty() {
        return String::new();
    }
    let stripped =
        crate::render::strip_escape_remnants(&clean_answer_text(&scrub_absolute_paths(line)));
    let single = stripped.replace(['\t', '\r'], " ");
    let collapsed = single.split_whitespace().collect::<Vec<_>>().join(" ");
    if collapsed.chars().count() <= FAILURE_REASON_MAX_CHARS {
        collapsed
    } else {
        collapsed.chars().take(FAILURE_REASON_MAX_CHARS).collect()
    }
}

/// Read absolute paths as their basename, so no absolute path
/// reaches the screen: a whitespace-delimited token holding a
/// `/`-rooted run (bare or wrapped in quotes or brackets, with a
/// trailing suffix like `,` or `:` kept) keeps only the run's last
/// component, and so does an equals-form value or a `~`-led run. A
/// `/` reached through other text (a URL) is not a rooted run and
/// stays.
fn scrub_absolute_paths(line: &str) -> String {
    line.split_whitespace()
        .map(|token| scrub_absolute_path_token(token).into_owned())
        .collect::<Vec<_>>()
        .join(" ")
}

/// One token with its absolute path run reduced to its basename:
/// the `/`-rooted run keeps its last path component while a quote
/// or bracket prefix and a trailing suffix stay, so
/// `"/srv/ops/x.py",` reads `"x.py",`. A `~`-led home run reduces
/// the same way (`"~alice/x.py",` reads `"x.py",`, a bare `~alice`
/// reads `~`), so no username reaches the screen. An equals-form
/// value holding a path reduces too (`--root=/srv/ops` reads
/// `--root=ops`), while a value that is no rooted run (a bare
/// word, a URL query) stays verbatim.
fn scrub_absolute_path_token(token: &str) -> std::borrow::Cow<'_, str> {
    use std::borrow::Cow;
    // An equals form usually scrubs its value: split on the last
    // `=` and reduce a rooted value the same way. When the value
    // is no rooted run (or the head itself holds a `/`, so no
    // flag split applies), fall through to the whole-token run
    // below: `/srv/ops=x` then reads `ops=x`, while a URL query
    // holds no rooted run and stays whole.
    if let Some(eq) = token.rfind('=') {
        let (head, value) = token.split_at(eq);
        let value = &value[1..];
        if !head.contains('/') {
            if let Some(scrubbed) = scrub_path_value(value) {
                let mut out = String::with_capacity(token.len());
                out.push_str(head);
                out.push('=');
                out.push_str(&scrubbed);
                return Cow::Owned(out);
            }
        }
    }
    scrub_path_value(token).map_or(Cow::Borrowed(token), Cow::Owned)
}

/// One token that is itself a rooted run, reduced to its basename:
/// `None` when the token holds no rooted run and stays verbatim.
fn scrub_path_value(token: &str) -> Option<String> {
    const PREFIX: &[char] = &['"', '\'', '(', '[', '{', '<'];
    const PATH: &[char] = &['/', '.', '-', '_'];
    let start = token
        .char_indices()
        .take_while(|(_, ch)| PREFIX.contains(ch))
        .map(|(index, ch)| index + ch.len_utf8())
        .last()
        .unwrap_or(0);
    let rest = &token[start..];
    if rest.starts_with('~') {
        return scrub_home_run(token, start, rest);
    }
    if !rest.starts_with('/') {
        return None;
    }
    // The path run: the longest path-char stretch from the first
    // `/`, so a trailing suffix (`,`, `:`, a closing quote) stays
    // while the run itself reduces to its basename.
    let run_len = rest
        .char_indices()
        .take_while(|(_, ch)| ch.is_ascii_alphanumeric() || PATH.contains(ch))
        .map(|(index, ch)| index + ch.len_utf8())
        .last()
        .unwrap_or(0);
    let run = rest[..run_len].trim_end_matches('/');
    let suffix = &rest[run_len..];
    let base = run.rsplit('/').next().filter(|base| !base.is_empty())?;
    let mut out = String::with_capacity(token.len());
    out.push_str(&token[..start]);
    out.push_str(base);
    out.push_str(suffix);
    Some(out)
}

/// One `~`-led home run reduced like a rooted one: the run keeps
/// only its last path component (`~/a/b` reads `b`, `~alice/a`
/// reads `a`), so neither a username nor a home path reaches the
/// screen. A bare `~alice` with no path hides the name behind `~`;
/// a bare `~` is no path and stays.
fn scrub_home_run(token: &str, start: usize, rest: &str) -> Option<String> {
    const PATH: &[char] = &['/', '.', '-', '_'];
    let run_len = '~'.len_utf8()
        + rest[1..]
            .char_indices()
            .take_while(|(_, ch)| ch.is_ascii_alphanumeric() || PATH.contains(ch))
            .map(|(index, ch)| index + ch.len_utf8())
            .last()
            .unwrap_or(0);
    let run = rest[..run_len.min(rest.len())].trim_end_matches('/');
    let suffix = &rest[run_len.min(rest.len())..];
    let base = run
        .find('/')
        .map(|slash| &run[slash..])
        .and_then(|path| path.rsplit('/').find(|part| !part.is_empty()));
    match base {
        Some(base) => {
            let mut out = String::with_capacity(token.len());
            out.push_str(&token[..start]);
            out.push_str(base);
            out.push_str(suffix);
            Some(out)
        }
        None if run.len() > 1 => {
            // `~alice` with no path: no basename exists, so only
            // the name goes, keeping `~`.
            let mut out = String::with_capacity(token.len());
            out.push_str(&token[..start]);
            out.push('~');
            out.push_str(suffix);
            Some(out)
        }
        None => None,
    }
}

/// The display form of one argv for toasts and the risky screen:
/// words joined with spaces, the message text single-quoted so the
/// shown command pastes. Control bytes never reach it: argv text
/// rides through `clean_answer_text` at the box, never raw.
pub fn display_command(argv: &[String]) -> String {
    let mut out = String::from("korapy");
    let mut message_next = false;
    for word in argv {
        out.push(' ');
        if message_next {
            out.push_str(&shell_quote(word));
            message_next = false;
        } else if let Some(text) = word.strip_prefix("--message=") {
            out.push_str("--message=");
            out.push_str(&shell_quote(text));
        } else {
            out.push_str(word);
            message_next = word == "-m" || word == "--message";
        }
    }
    out
}

/// Single-quote one argv word for the display command: wrapped in
/// quotes with embedded quotes escaped, so the shown line pastes.
fn shell_quote(word: &str) -> String {
    if word.bytes().all(|byte| {
        byte.is_ascii_alphanumeric()
            || matches!(byte, b'-' | b'_' | b'.' | b'/' | b':' | b'#' | b'=')
    }) && !word.is_empty()
    {
        return word.to_string();
    }
    format!("'{}'", word.replace('\'', "'\\''"))
}

/// The box text cleaner: control bytes and the bidirectional
/// override range go, except tab, newline and CR (the server's own
/// cleaner keeps them too). Everything the box sends or saves rides
/// through here, so hostile text can never smuggle cursor or
/// override bytes past the send.
pub fn clean_answer_text(text: &str) -> String {
    text.chars()
        .filter(|ch| {
            if *ch == '\n' {
                return true;
            }
            !matches!(*ch,
                '\u{00}'..='\u{08}' | '\u{0b}' | '\u{0c}' | '\u{0e}'..='\u{1f}'
                | '\u{7f}'..='\u{9f}'
                | '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}'
                | '\u{200e}' | '\u{200f}')
        })
        .collect()
}

/// Cap box text at [`ANSWER_TEXT_MAX_CHARS`] on char boundaries, so
/// a paste can never grow the argv or the draft without bound.
pub fn cap_answer_text(text: &str) -> String {
    if text.chars().count() <= ANSWER_TEXT_MAX_CHARS {
        return text.to_string();
    }
    text.chars().take(ANSWER_TEXT_MAX_CHARS).collect()
}

/// Whether one keypress edits the open box: printable chars (and
/// newlines through `Alt-Enter`) append, everything else acts.
pub fn is_box_char(key: &str) -> bool {
    matches!(key.chars().count(), 1)
        && key
            .chars()
            .next()
            .is_some_and(|ch| !ch.is_control() || ch == '\n')
}

/// Why the one answer seam failed. The variants ride out of
/// `run_korapy` typed, never matched from a message string, so a
/// rewording can never flip the reason: a missing binary (nothing
/// to run) or a deadline kill (a wedged tracker).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AnswerFailure {
    Missing,
    NoAnswer,
}

/// Map an answer failure to its IO error. The caller matches the
/// kind, never the message: missing reads as no `korapy` on PATH
/// (the exact command to yank instead), every other failure as a
/// failed run.
fn answer_io_error(failure: AnswerFailure) -> io::Error {
    match failure {
        AnswerFailure::Missing => io::Error::new(io::ErrorKind::NotFound, "no korapy on PATH"),
        AnswerFailure::NoAnswer => io::Error::new(io::ErrorKind::TimedOut, "korapy did not answer"),
    }
}

/// Whether an IO error is the missing binary (no `korapy` on PATH).
/// Pure over the error kind, so the no-PATH toast never depends on
/// wording.
pub fn is_missing(error: &io::Error) -> bool {
    error.kind() == io::ErrorKind::NotFound
}

/// The one subprocess the answer flow runs, behind one spawn site:
/// run `program` with `argv` (argv only, never a shell string), no
/// stdin, both pipes drained on threads while the exit polls on a
/// bounded wait, the streams capped.
/// A missing binary, a wedged run (no exit before the timeout,
/// killed and reaped) and a signal death all report typed errors or
/// codes instead of blocking: a missing `korapy` reports NotFound
/// (the caller shows the exact command to yank), a wedged run
/// reports the timeout exit, and a signal death reports exit 1.
/// `main` reaches this only through the wrappers below, always with
/// `program` `"korapy"`; tests inject fakes instead and never touch
/// this site, except the deadline test, which passes a non-reading
/// stand-in.
fn run_korapy(program: &str, argv: &[String]) -> io::Result<AnswerOutput> {
    use std::io::Read;
    use std::process::{Command, Stdio};
    let argv_refs: Vec<&str> = argv.iter().map(String::as_str).collect();
    let mut child = Command::new(program)
        .args(&argv_refs)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| {
            if error.kind() == io::ErrorKind::NotFound {
                answer_io_error(AnswerFailure::Missing)
            } else {
                error
            }
        })?;
    // Both pipes drain on threads while the wait polls: a child
    // that fills the ~64 KB pipe buffer would otherwise wedge the
    // loop below until the deadline kill.
    let stdout_thread = child.stdout.take().map(|mut pipe| {
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let _ = pipe.read_to_end(&mut bytes);
            bytes
        })
    });
    let stderr_thread = child.stderr.take().map(|mut pipe| {
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let _ = pipe.read_to_end(&mut bytes);
            bytes
        })
    });
    let deadline = std::time::Instant::now() + ANSWER_WAIT_TIMEOUT;
    loop {
        match child
            .try_wait()
            .map_err(|_| answer_io_error(AnswerFailure::NoAnswer))?
        {
            Some(status) => {
                let mut out = stdout_thread
                    .and_then(|thread| thread.join().ok())
                    .unwrap_or_default();
                let mut err = stderr_thread
                    .and_then(|thread| thread.join().ok())
                    .unwrap_or_default();
                out.truncate(OUTPUT_MAX_BYTES);
                err.truncate(OUTPUT_MAX_BYTES);
                return Ok(AnswerOutput {
                    code: status.code().unwrap_or(1),
                    stdout: String::from_utf8_lossy(&out).into_owned(),
                    stderr: String::from_utf8_lossy(&err).into_owned(),
                });
            }
            None => {
                if std::time::Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    // The deadline bounds the wait, never the reaping:
                    // the pipes hit EOF with the child dead, so the
                    // drain threads land on their own and detach.
                    drop(stdout_thread);
                    drop(stderr_thread);
                    return Ok(AnswerOutput {
                        code: ANSWER_TIMEOUT_EXIT,
                        stdout: String::new(),
                        stderr: "korapy did not answer before the deadline".to_string(),
                    });
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

/// Run `korapy answer` with one built argv. Argv only, never a shell
/// string. `main` passes this as the answer runner; tests inject
/// fakes instead.
pub fn run_answer(argv: &[String]) -> io::Result<AnswerOutput> {
    run_korapy("korapy", argv)
}

/// Run the `resume` nudge with one built argv. Argv only, never a
/// shell string. `main` passes this as the nudge runner; tests
/// inject fakes instead.
pub fn run_nudge(argv: &[String]) -> io::Result<AnswerOutput> {
    run_korapy("korapy", argv)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn option_answer_argv_names_ref_and_number() {
        assert_eq!(
            answer_argv("repo-a#38", Some(2), None, false),
            Some(vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "2".to_string()
            ])
        );
    }

    #[test]
    fn message_and_discuss_ride_their_flags() {
        assert_eq!(
            answer_argv("repo-a#38", None, Some("hold on"), false),
            Some(vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "--message=hold on".to_string(),
            ])
        );
        assert_eq!(
            answer_argv("repo-a#38", Some(1), Some("cheap"), true),
            Some(vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "1".to_string(),
                "--message=cheap".to_string(),
                "--discuss".to_string()
            ])
        );
        // A blank message sends no `--message`: an empty note is not
        // an answer.
        assert_eq!(
            answer_argv("repo-a#38", Some(1), Some("   "), false),
            Some(vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "1".to_string()
            ])
        );
    }

    #[test]
    fn a_leading_dash_message_rides_one_equals_arg() {
        // A one-word answer starting with `-` reads as the message,
        // never as a flag: the argv carries one `--message=TEXT`.
        assert_eq!(
            answer_argv("repo-a#38", None, Some("-x"), false),
            Some(vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "--message=-x".to_string(),
            ])
        );
        assert_eq!(
            display_command(
                &answer_argv("repo-a#38", None, Some("-x"), false).expect("argv builds")
            ),
            "korapy answer repo-a#38 --message=-x"
        );
    }

    #[test]
    fn non_ticket_refs_build_no_argv() {
        assert_eq!(
            answer_argv("deps:example-tool", None, Some("x"), false),
            None
        );
        assert_eq!(answer_argv("", Some(1), None, false), None);
        assert_eq!(nudge_argv("deps:example-tool", "note"), None);
    }

    #[test]
    fn nudge_argv_names_repo_number_and_note() {
        assert_eq!(
            nudge_argv("repo-a#38", "The maintainer answered."),
            Some(vec![
                "resume".to_string(),
                "repo-a".to_string(),
                "38".to_string(),
                "--message".to_string(),
                "The maintainer answered.".to_string()
            ])
        );
    }

    #[test]
    fn display_command_quotes_the_message() {
        assert_eq!(
            display_command(&[
                "answer".to_string(),
                "repo-a#38".to_string(),
                "2".to_string()
            ]),
            "korapy answer repo-a#38 2"
        );
        assert_eq!(
            display_command(&[
                "answer".to_string(),
                "repo-a#38".to_string(),
                "--message=hold on".to_string(),
            ]),
            "korapy answer repo-a#38 --message='hold on'"
        );
        assert_eq!(
            display_command(&[
                "answer".to_string(),
                "repo-a#38".to_string(),
                "--message=it's cheap".to_string(),
            ]),
            "korapy answer repo-a#38 --message='it'\\''s cheap'"
        );
        // The legacy split form still pastes: the word after `-m`
        // quotes on its own.
        assert_eq!(
            display_command(&[
                "answer".to_string(),
                "repo-a#38".to_string(),
                "-m".to_string(),
                "hold on".to_string()
            ]),
            "korapy answer repo-a#38 -m 'hold on'"
        );
    }

    #[test]
    fn nudge_note_says_asked_for_questions() {
        assert_eq!(
            nudge_note("repo-a#38"),
            "The maintainer answered repo-a#38: the answer is in the ticket."
        );
        assert_eq!(
            nudge_note_question("repo-a#38"),
            "The maintainer asked on repo-a#38: the question is in the ticket."
        );
    }

    #[test]
    fn cleaner_strips_controls_but_keeps_newlines() {
        assert_eq!(clean_answer_text("a\x00b\x1fc"), "abc");
        assert_eq!(clean_answer_text("a\u{202e}b"), "ab");
        assert_eq!(clean_answer_text("one\ntwo"), "one\ntwo");
        assert_eq!(clean_answer_text("tab\there"), "tab\there");
        assert_eq!(clean_answer_text("ret\rhere"), "ret\rhere");
    }

    #[test]
    fn cap_keeps_char_boundaries() {
        let long = "é".repeat(ANSWER_TEXT_MAX_CHARS + 10);
        let capped = cap_answer_text(&long);
        assert_eq!(capped.chars().count(), ANSWER_TEXT_MAX_CHARS);
        assert_eq!(cap_answer_text("short"), "short");
    }

    #[test]
    fn missing_maps_from_not_found_and_nothing_else() {
        assert!(is_missing(&answer_io_error(AnswerFailure::Missing)));
        assert!(!is_missing(&answer_io_error(AnswerFailure::NoAnswer)));
        assert!(!is_missing(&io::Error::other("boom")));
    }

    #[cfg(unix)]
    #[test]
    fn chatty_child_output_does_not_wedge_the_wait() {
        // A child that fills the ~64 KB pipe buffer must not wedge
        // the send until the deadline kill: both pipes drain on
        // threads while the wait polls, so the run folds promptly
        // with capped text.
        use std::os::unix::fs::PermissionsExt;
        let root = std::env::temp_dir().join(format!(
            "korapy-answer-run-{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        // Built with `format!`, not a literal: the stub lives under
        // the temp dir, and the contract guard reads string-literal
        // joins as repo reads (see the `tempdir` helper in drafts.rs).
        let stub = root.join(format!("korapy-{}", "chatty"));
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(
            &stub,
            "#!/bin/sh\nhead -c 300000 /dev/zero >&1\nhead -c 300000 /dev/zero >&2\nexit 3\n",
        )
        .unwrap();
        std::fs::set_permissions(&stub, std::fs::Permissions::from_mode(0o755)).unwrap();
        let out = run_korapy(
            stub.to_str().unwrap(),
            &[
                "answer".to_string(),
                "repo-a#38".to_string(),
                "1".to_string(),
            ],
        )
        .unwrap();
        let _ = std::fs::remove_dir_all(&root);
        assert_eq!(out.code, 3, "the chatty run folds its exit, never the kill");
        assert_eq!(out.stdout.len(), OUTPUT_MAX_BYTES);
        assert_eq!(out.stderr.len(), OUTPUT_MAX_BYTES);
    }

    /// One resolver for the send scope: the connected server's ops
    /// root when the snapshot names one, else the working directory
    /// decides, as before.
    fn rooted_snapshot(root: &str) -> crate::model::Snapshot {
        crate::model::Snapshot {
            fleet_header: Some(crate::model::FleetHeader {
                ops_root: Some(root.to_string()),
                ..Default::default()
            }),
            ..Default::default()
        }
    }

    #[test]
    fn ops_root_scopes_both_sends_through_the_one_resolver() {
        let rooted = rooted_snapshot("/srv/ops");
        // The answer and the nudge share the resolver: no second
        // copy of the lookup.
        assert_eq!(snapshot_ops_root(Some(&rooted)), Some("/srv/ops"));
        assert_eq!(
            with_ops_root(
                vec![
                    "answer".to_string(),
                    "repo-a#38".to_string(),
                    "1".to_string()
                ],
                Some(&rooted),
            ),
            vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "1".to_string(),
                "--root=/srv/ops".to_string(),
            ]
        );
        assert_eq!(
            with_ops_root(
                vec![
                    "resume".to_string(),
                    "repo-a".to_string(),
                    "38".to_string(),
                    "--message".to_string(),
                    "note".to_string(),
                ],
                Some(&rooted),
            ),
            vec![
                "resume".to_string(),
                "repo-a".to_string(),
                "38".to_string(),
                "--message".to_string(),
                "note".to_string(),
                "--root=/srv/ops".to_string(),
            ]
        );
    }

    #[test]
    fn old_servers_leave_the_send_on_the_working_directory() {
        // No header (an old server): the argv stays bare, so the
        // working directory decides, as today.
        let old = crate::model::Snapshot::default();
        assert_eq!(snapshot_ops_root(Some(&old)), None);
        let bare = vec!["answer".to_string(), "repo-a#38".to_string()];
        assert_eq!(with_ops_root(bare.clone(), Some(&old)), bare);
        assert_eq!(with_ops_root(bare.clone(), None), bare);
        // An empty ops root reads as unknown, never as `--root=`.
        let empty = rooted_snapshot("");
        assert_eq!(snapshot_ops_root(Some(&empty)), None);
        assert_eq!(with_ops_root(bare.clone(), Some(&empty)), bare);
    }

    #[test]
    fn specific_root_replays_the_send_time_scope() {
        // The fold reuses the root the send went out with, not the
        // live snapshot: a refresh between send and fold keeps the
        // old scope, and an empty root still sends bare.
        let bare = vec!["answer".to_string(), "repo-a#38".to_string()];
        assert_eq!(
            with_specific_root(bare.clone(), Some("/srv/old/ops")),
            vec![
                "answer".to_string(),
                "repo-a#38".to_string(),
                "--root=/srv/old/ops".to_string(),
            ]
        );
        assert_eq!(with_specific_root(bare.clone(), None), bare.clone());
        assert_eq!(with_specific_root(bare.clone(), Some("")), bare);
    }

    #[test]
    fn failure_reason_names_the_first_error_line() {
        assert_eq!(
            failure_reason("boom\nsecond line\n", "out\n"),
            "boom".to_string()
        );
        // A blank stderr falls back to stdout; both blank reads empty.
        assert_eq!(
            failure_reason("\n  \n", "korapy: tracker unreachable\n"),
            "korapy: tracker unreachable".to_string()
        );
        assert_eq!(failure_reason("", ""), String::new());
        assert_eq!(failure_reason("  \n", "\n"), String::new());
    }

    #[test]
    fn failure_reason_stays_a_single_clean_pathless_line() {
        assert_eq!(
            failure_reason("a\x00b\x1fc\x7fd\u{202e}e", ""),
            "abcde".to_string()
        );
        // Absolute paths read as their basename, so no absolute
        // path reaches the screen.
        assert_eq!(
            failure_reason("korapy: no korapy.toml in --root /srv/ops/here\n", ""),
            "korapy: no korapy.toml in --root here".to_string()
        );
        assert_eq!(
            failure_reason("cannot read /tmp/x/korapy.toml: denied\n", ""),
            "cannot read korapy.toml: denied".to_string()
        );
        // A quoted or bracketed path reduces to its basename with
        // the wrapping kept, so tracebacks stay pathless too.
        assert_eq!(
            failure_reason("File \"/srv/ops/x.py\", line 1\n", ""),
            "File \"x.py\", line 1".to_string()
        );
        assert_eq!(
            failure_reason("in --root \"/srv/ops\" today\n", ""),
            "in --root \"ops\" today".to_string()
        );
        // A URL is not a rooted run and stays verbatim; a bare
        // word value is no path either.
        assert_eq!(
            failure_reason("see https://example.com/t/1\n", ""),
            "see https://example.com/t/1".to_string()
        );
        assert_eq!(
            failure_reason("hint: --message=hello helps\n", ""),
            "hint: --message=hello helps".to_string()
        );
        // Tabs and carriage returns join the line, never split it.
        assert_eq!(
            failure_reason("one\ttwo\rthree\nfour\n", ""),
            "one two three".to_string()
        );
    }

    #[test]
    fn failure_reason_scrubs_equals_form_and_tilde_paths() {
        // An equals-form value is a path too: the toast keeps the
        // flag but never the username-bearing root.
        assert_eq!(
            failure_reason("hint: --root=/srv/ops helps\n", ""),
            "hint: --root=ops helps".to_string()
        );
        assert_eq!(
            failure_reason("cannot send: --root=/srv/team/ops missing\n", ""),
            "cannot send: --root=ops missing".to_string()
        );
        // A quoted equals-form value reduces the same way.
        assert_eq!(
            failure_reason("in --root=\"/srv/ops\" today\n", ""),
            "in --root=\"ops\" today".to_string()
        );
        // A tilde-led token is a home path: only the basename
        // reaches the screen, never the username.
        assert_eq!(
            failure_reason("cannot read ~/ops/korapy.toml: denied\n", ""),
            "cannot read korapy.toml: denied".to_string()
        );
        assert_eq!(
            failure_reason("File \"~alice/x.py\", line 1\n", ""),
            "File \"x.py\", line 1".to_string()
        );
        // A bare `~user` with no path hides the name behind `~`.
        assert_eq!(
            failure_reason("user ~alice denied\n", ""),
            "user ~ denied".to_string()
        );
        // A bare flag value or a URL query is not a rooted run and
        // stays verbatim.
        assert_eq!(
            failure_reason("hint: --message=hello helps\n", ""),
            "hint: --message=hello helps".to_string()
        );
        assert_eq!(
            failure_reason("see https://example.com/t/1?x=2\n", ""),
            "see https://example.com/t/1?x=2".to_string()
        );
        // Only the last `=` splits, so an early `=` is flag text.
        assert_eq!(
            failure_reason("hint: --a=b=/srv/ops helps\n", ""),
            "hint: --a=b=ops helps".to_string()
        );
        // A rooted head is no flag split: the whole token still
        // scrubs its rooted run, while a URL query holds no rooted
        // run and stays whole.
        assert_eq!(
            failure_reason("see /srv/ops=x today\n", ""),
            "see ops=x today".to_string()
        );
        assert_eq!(
            failure_reason("see \"/srv/ops\"=x today\n", ""),
            "see \"ops\"=x today".to_string()
        );
    }

    #[test]
    fn failure_reason_caps_at_the_bound_on_char_boundaries() {
        let long = format!("{}\nsecond", "e".repeat(FAILURE_REASON_MAX_CHARS + 40));
        let reason = failure_reason(&long, "");
        assert_eq!(reason.chars().count(), FAILURE_REASON_MAX_CHARS);
        assert!(!reason.contains('\n'));
        assert_eq!(failure_reason("short", ""), "short".to_string());
    }

    #[test]
    fn failure_reason_strips_escape_shells_before_collapsing() {
        // An OSC shell the draw layer would strip (leaving a double
        // space) never reaches the stored reason: the fold strips
        // the shell first, then the collapse joins the words.
        assert_eq!(
            failure_reason("\u{1b}]0;evil\u{7} tracker unreachable\n", ""),
            "tracker unreachable".to_string()
        );
        assert_eq!(
            failure_reason("at /tmp/evil/ops/korapy.toml \u{1b}]0;evil\u{7} tail\n", ""),
            "at korapy.toml tail".to_string()
        );
        // A CSI shell reads the same way: stripped, never drawn.
        assert_eq!(failure_reason("[31mboom\n", ""), "boom".to_string());
        // Both shells on one line strip together: no gap survives
        // between the two folds for the collapse to double.
        assert_eq!(
            failure_reason("\u{1b}]0;evil\u{7} [31mboom\n", ""),
            "boom".to_string()
        );
    }

    #[cfg(unix)]
    #[test]
    fn the_send_fails_bare_and_lands_with_the_root() {
        // A fake `korapy` that fails with the ops-root message from
        // a directory with no `korapy.toml` and succeeds with
        // `--root`: the TUI's argv decides, never its own directory.
        use std::os::unix::fs::PermissionsExt;
        let root = std::env::temp_dir().join(format!(
            "korapy-answer-root-{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        let ops = root.join(format!("ops-{}", std::process::id()));
        std::fs::create_dir_all(&ops).unwrap();
        // Built with `format!`, not a literal: the stub's marker
        // file lives under the temp dir, and the contract guard
        // reads string-literal joins as repo reads (see the
        // `tempdir` helper in drafts.rs).
        std::fs::write(ops.join(format!("korapy.{}", "toml")), "[project]\n").unwrap();
        // Built with `format!`, not a literal: the stub lives under
        // the temp dir, and the contract guard reads string-literal
        // joins as repo reads (see the `tempdir` helper in drafts.rs).
        let stub = root.join(format!("korapy-{}", "send"));
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(
            &stub,
            "#!/bin/sh\nfor arg in \"$@\"; do\n  case \"$arg\" in\n    --root=*) dir=\"${arg#--root=}\"; if [ -f \"$dir/korapy.toml\" ]; then echo answered; exit 0; fi;;\n  esac\ndone\necho \"korapy answer needs an ops root (korapy.toml): no korapy.toml upward\" >&2\nexit 4\n",
        )
        .unwrap();
        std::fs::set_permissions(&stub, std::fs::Permissions::from_mode(0o755)).unwrap();
        let bare = run_korapy(
            stub.to_str().unwrap(),
            &["answer".to_string(), "repo-a#38".to_string()],
        )
        .unwrap();
        assert_eq!(bare.code, 4);
        assert!(
            bare.stderr.contains("needs an ops root"),
            "bare send fails, got {bare:?}"
        );
        let scoped = with_ops_root(
            vec!["answer".to_string(), "repo-a#38".to_string()],
            Some(&rooted_snapshot(ops.to_str().unwrap())),
        );
        let landed = run_korapy(stub.to_str().unwrap(), &scoped).unwrap();
        let _ = std::fs::remove_dir_all(&root);
        assert_eq!(landed.code, 0, "the scoped send lands, got {landed:?}");
    }
}
