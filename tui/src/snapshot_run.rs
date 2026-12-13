//! Run `korapy snapshot --json` behind one seam.
//!
//! The local fleet reads directly through the existing read-only
//! snapshot path (the same document `korapy snapshot --json`
//! prints), never through the long-lived API process, so stopping
//! or crashing the API changes nothing on screen. Argv only, never
//! a shell string; the run happens on the fetch worker thread, so a
//! slow read can never stall keys, redraws or the ticker. `main`
//! reaches this only through the wrapper below, always with
//! `program` `"korapy"`; tests inject fakes instead and never touch
//! this site, except the deadline test, which passes a non-reading
//! stand-in through the timeout override.

use std::time::Duration;

use crate::client::{ClientError, SnapshotFetch};
use crate::model::Snapshot;

/// How long the seam waits for `korapy` to exit before giving up on
/// it: the snapshot build walks the whole host, so the bound is
/// generous, and the run itself happens off the UI thread, so a slow
/// build can never stall the dashboard. A kill on expiry reports
/// the timeout detail below, never a hang.
pub const SNAPSHOT_WAIT_TIMEOUT: Duration = Duration::from_secs(60);

/// The exit the seam reports when the run outlives its bound: the
/// `timeout(1)` convention, so a wedged read fails with a code,
/// like every other nonzero exit.
pub const SNAPSHOT_TIMEOUT_EXIT: i32 = 124;

/// The body cap: the largest snapshot reply the seam will parse.
/// Past it the read fails instead of growing without bound; the
/// client cap for the API routes stays the sibling bound.
pub const SNAPSHOT_BODY_CAP: usize = 512 * 1024;

/// One finished direct read: the snapshot document plus the
/// whole-call read time in seconds for the slow-read line.
#[derive(Debug, Clone, PartialEq)]
pub struct DirectSnapshot {
    /// The parsed document, exactly what `korapy snapshot --json`
    /// printed.
    pub snapshot: Box<Snapshot>,
    /// The whole-call read time in seconds.
    pub read_s: u64,
}

/// What the direct read reports instead of panicking: one detail
/// string the title and footer print, naming what failed.
#[derive(Debug, Clone, PartialEq)]
pub struct DirectError {
    /// The failure detail: the spawn error, the exit with the first
    /// error line, the timeout, the over-cap body, or the parse
    /// error. Never a shell string, never a raw path.
    pub detail: String,
}

impl std::fmt::Display for DirectError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "snapshot read failed: {}", self.detail)
    }
}

/// The `korapy snapshot --json` argv: the one fixed read, so the
/// seam can never reshape the query.
pub fn snapshot_argv() -> Vec<String> {
    vec!["snapshot".to_string(), "--json".to_string()]
}

/// The fleet poll: one direct read mapped into the fetch answer
/// the pure transition owns, so the worker, the startup probe and
/// the plain path share the one mapping. A good read arrives as a
/// fresh snapshot with no ETag (direct reads are never
/// conditional); a failed read arrives as the direct detail, folded
/// beside the API answers so Home and Agents never depend on the
/// API process.
pub fn run_direct_fetch() -> Result<SnapshotFetch, ClientError> {
    run_direct_fetch_from("korapy")
}

/// The fleet poll with a chosen program: production passes
/// `korapy`, and tests inject a fake script printing one snapshot
/// document, so no test ever runs the real host read.
pub fn run_direct_fetch_from(program: &str) -> Result<SnapshotFetch, ClientError> {
    match run_snapshot(program) {
        Ok(direct) => Ok(SnapshotFetch::Fresh {
            snapshot: direct.snapshot,
            etag: None,
            read_s: direct.read_s,
        }),
        Err(error) => Err(ClientError::Direct(error.detail)),
    }
}

/// The seam behind `run_direct`: the one `Command` site, running
/// its program parameter with the fixed argv, stdin closed and its
/// exit read on a bounded wait. A missing `korapy` reports NotFound
/// (the caller names the exact command), a wedged run reports the
/// timeout exit, and a signal death names the signal.
fn run_snapshot(program: &str) -> Result<DirectSnapshot, DirectError> {
    run_snapshot_with_timeout(program, SNAPSHOT_WAIT_TIMEOUT)
}

/// The seam with an injectable bound: production passes
/// `SNAPSHOT_WAIT_TIMEOUT`, and the deadline test passes a short
/// stand-in so a wedged fake fails fast instead of holding the
/// suite.
fn run_snapshot_with_timeout(
    program: &str,
    timeout: Duration,
) -> Result<DirectSnapshot, DirectError> {
    use std::io::Read;
    use std::process::{Command, Stdio};
    let started = std::time::Instant::now();
    // The one fixed read, through the one argv helper, so the seam
    // can never reshape the query.
    let mut child = Command::new(program)
        .args(snapshot_argv())
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| {
            if error.kind() == std::io::ErrorKind::NotFound {
                DirectError {
                    detail: "korapy snapshot --json: korapy not found on PATH".to_string(),
                }
            } else {
                DirectError {
                    detail: error.to_string(),
                }
            }
        })?;
    // Both pipes drain on threads while the wait polls: a snapshot
    // that fills the ~64 KB pipe buffer would otherwise wedge the
    // loop below until the deadline kill. Each drain stops one byte
    // past the body cap, so the cap bounds the threads' memory, not
    // just the parse below: the gather-then-check order can never
    // buffer a body the seam refuses to read.
    let stdout_thread = child.stdout.take().map(|pipe| {
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let _ = pipe
                .take((SNAPSHOT_BODY_CAP + 1) as u64)
                .read_to_end(&mut bytes);
            bytes
        })
    });
    let stderr_thread = child.stderr.take().map(|pipe| {
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let _ = pipe
                .take((SNAPSHOT_BODY_CAP + 1) as u64)
                .read_to_end(&mut bytes);
            bytes
        })
    });
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match child.try_wait().map_err(|error| DirectError {
            detail: error.to_string(),
        })? {
            Some(status) => {
                let mut out = stdout_thread
                    .and_then(|thread| thread.join().ok())
                    .unwrap_or_default();
                let mut err = stderr_thread
                    .and_then(|thread| thread.join().ok())
                    .unwrap_or_default();
                if out.len() > SNAPSHOT_BODY_CAP {
                    return Err(DirectError {
                        detail: "output over the cap".to_string(),
                    });
                }
                out.truncate(SNAPSHOT_BODY_CAP);
                err.truncate(SNAPSHOT_BODY_CAP);
                if !status.success() {
                    // The first error line names the failure; an
                    // empty one reads as the bare exit. A signal
                    // death has no exit code, so it names the
                    // signal instead of misreporting an exit.
                    let reason = crate::answer_run::failure_reason(
                        &String::from_utf8_lossy(&err),
                        &String::from_utf8_lossy(&out),
                    );
                    let detail = match status.code() {
                        Some(code) if reason.is_empty() => format!("exit {code}"),
                        Some(code) => format!("exit {code}: {reason}"),
                        None if reason.is_empty() => "killed by signal".to_string(),
                        None => format!("killed by signal: {reason}"),
                    };
                    return Err(DirectError { detail });
                }
                let snapshot: Snapshot =
                    serde_json::from_slice(&out).map_err(|error| DirectError {
                        detail: format!("invalid snapshot: {error}"),
                    })?;
                return Ok(DirectSnapshot {
                    snapshot: Box::new(snapshot),
                    read_s: crate::client::ceil_secs(started.elapsed()),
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
                    return Err(DirectError {
                        detail: format!(
                            "korapy snapshot --json did not answer before the deadline (exit {SNAPSHOT_TIMEOUT_EXIT})"
                        ),
                    });
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn snapshot_argv_names_the_fixed_json_read() {
        assert_eq!(
            snapshot_argv(),
            vec!["snapshot".to_string(), "--json".to_string()]
        );
    }

    #[test]
    fn direct_error_displays_the_snapshot_read_failure() {
        assert_eq!(
            DirectError {
                detail: "exit 3: nothing to report".to_string(),
            }
            .to_string(),
            "snapshot read failed: exit 3: nothing to report"
        );
    }

    /// Write one executable fake `korapy` and return its path. The
    /// stub joins as a script path, never a shell string (see the
    /// `tempdir` helper in drafts.rs).
    #[cfg(unix)]
    fn fake_korapy(body: &str) -> std::path::PathBuf {
        use std::os::unix::fs::PermissionsExt;
        let root = std::env::temp_dir().join(format!(
            "korapy-snapshot-run-{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        let stub = root.join("korapy");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(&stub, body).unwrap();
        std::fs::set_permissions(&stub, std::fs::Permissions::from_mode(0o755)).unwrap();
        stub
    }

    #[cfg(unix)]
    #[test]
    fn a_ready_body_parses_into_the_model() {
        let stub = fake_korapy(
            "#!/bin/sh\nprintf '{\"schema_version\": 14, \"fleet_header\": {\"host\": \"host-1\", \"now\": 1000.0}}'\n",
        );
        let out = run_snapshot(stub.to_str().unwrap()).unwrap();
        assert_eq!(out.snapshot.schema_version, 14);
        assert_eq!(
            out.snapshot
                .fleet_header
                .as_ref()
                .and_then(|header| header.host.as_deref()),
            Some("host-1")
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_nonzero_exit_names_the_first_error_line() {
        let stub = fake_korapy(
            "#!/bin/sh\necho 'korapy snapshot: nothing to report: every section failed' >&2\nexit 3\n",
        );
        let err = run_snapshot(stub.to_str().unwrap()).unwrap_err();
        assert_eq!(
            err.detail,
            "exit 3: korapy snapshot: nothing to report: every section failed"
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_signal_death_names_the_signal_not_an_exit() {
        let stub = fake_korapy("#!/bin/sh\nkill -9 $$\n");
        let err = run_snapshot(stub.to_str().unwrap()).unwrap_err();
        assert!(
            err.detail.contains("signal"),
            "a signal death names the signal, got {:?}",
            err.detail
        );
        assert!(
            !err.detail.contains("exit 1"),
            "a signal death never misreports an exit, got {:?}",
            err.detail
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_missing_korapy_names_the_command() {
        let err = run_snapshot("/nonexistent-korapy-binary-2171").unwrap_err();
        assert!(
            err.detail.contains("korapy snapshot --json"),
            "a missing binary names the exact command, got {:?}",
            err.detail
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_wedged_read_fails_fast_on_the_bound() {
        let stub = fake_korapy("#!/bin/sh\nsleep 30\n");
        let err =
            run_snapshot_with_timeout(stub.to_str().unwrap(), Duration::from_secs(1)).unwrap_err();
        assert!(
            err.detail.contains("deadline"),
            "a wedged read names the deadline, got {:?}",
            err.detail
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn an_oversized_body_fails_instead_of_growing() {
        // A body past the cap never parses: the seam fails closed
        // instead of growing without bound.
        let stub = fake_korapy("#!/bin/sh\nhead -c 600000 /dev/zero\n");
        let err = run_snapshot(stub.to_str().unwrap()).unwrap_err();
        assert!(
            err.detail.contains("cap"),
            "an oversized body names the cap, got {:?}",
            err.detail
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }

    #[cfg(unix)]
    #[test]
    fn a_non_json_body_names_the_parse_failure() {
        let stub = fake_korapy("#!/bin/sh\nprintf 'not json'\n");
        let err = run_snapshot(stub.to_str().unwrap()).unwrap_err();
        assert!(
            err.detail.contains("invalid snapshot"),
            "a bad body names the parse failure, got {:?}",
            err.detail
        );
        let _ = std::fs::remove_dir_all(stub.parent().unwrap());
    }
}
