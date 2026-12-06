//! The answer-flow drafts: what the maintainer typed, kept locally.
//!
//! A failed post, a closed terminal or an `Esc` keeps the typed
//! discuss or answer text, and the next open of the same Decision
//! restores it with a `draft restored` line; the draft is deleted
//! when the post succeeds. The draft lives under the TUI state
//! directory (`<state>/tui-drafts/<ref>.md`, mode 0600, dir 0700),
//! never the answer's only copy: the ticket comment is the answer,
//! the draft only the unsent words. The file carries only the typed
//! text: no paths, no personal data. Reads and writes run in `main`
//! through the effects; `update` stays pure over `Env`.

use std::io;
use std::path::PathBuf;

/// The draft directory name under the state base: one file per
/// decision ref lives here.
pub const DRAFTS_DIRNAME: &str = "tui-drafts";

/// The application suffix the XDG state base carries, mirroring
/// `paths.state_dir` (kept as constants, like `saved.rs`, so the
/// image-coverage scan never reads them as repo-relative paths).
const STATE_SUFFIX: &str = "korapy";

/// The state default below `$HOME`, mirroring `paths.state_dir`.
const STATE_DEFAULT_DIR: &str = ".local/state";

/// The environment the draft paths resolve from: read once at the
/// seam in `main`, so `update` and friends stay pure over `Env`.
#[derive(Debug, Clone, Default)]
pub struct Env {
    /// The `KORAPY_STATE` override, used as given when absolute.
    pub korapy_state: Option<String>,
    /// The `XDG_STATE_HOME` base, plus `korapy` when absolute.
    pub xdg_state_home: Option<String>,
    /// The `HOME` fallback base for `~/.local/state/korapy`.
    pub home: Option<String>,
}

impl Env {
    /// The live environment: the one read of the process variables,
    /// at the seam, so `update` and friends stay pure over `Env`.
    pub fn live() -> Env {
        Env {
            korapy_state: std::env::var("KORAPY_STATE").ok(),
            xdg_state_home: std::env::var("XDG_STATE_HOME").ok(),
            home: std::env::var("HOME").ok(),
        }
    }
}

/// The absolute override value, else `None`: empty counts as unset
/// and a relative value is refused (never a directory the
/// configuration never named).
fn override_value(value: Option<&str>) -> Option<PathBuf> {
    let raw = value.filter(|text| !text.is_empty())?;
    let expanded = if let Some(rest) = raw.strip_prefix("~/") {
        // Only `~` itself expands here; the state default below
        // owns the `~/.local/state` shape.
        rest.to_string()
    } else {
        raw.to_string()
    };
    let path = PathBuf::from(expanded);
    if !path.is_absolute() {
        return None;
    }
    Some(path)
}

/// The state base, mirroring `paths.state_dir`: the absolute
/// `KORAPY_STATE` value used as given, else the absolute
/// `XDG_STATE_HOME` value plus `korapy`, else
/// `~/.local/state/korapy`. A set-but-unusable override reads as no
/// base instead of falling through.
fn state_base(env: &Env) -> Option<PathBuf> {
    if let Some(path) = override_value(env.korapy_state.as_deref()) {
        return Some(path);
    }
    if override_value(env.korapy_state.as_deref()).is_none()
        && env
            .korapy_state
            .as_deref()
            .is_some_and(|text| !text.is_empty())
    {
        return None;
    }
    if let Some(xdg) = override_value(env.xdg_state_home.as_deref()) {
        return Some(xdg.join(STATE_SUFFIX));
    }
    let home = env.home.as_deref().filter(|text| !text.is_empty())?;
    Some(
        PathBuf::from(home)
            .join(STATE_DEFAULT_DIR)
            .join(STATE_SUFFIX),
    )
}

/// The file name for one decision ref: letters and digits ride
/// through, everything else folds to one `_`, so the ref can never
/// escape the drafts directory. Empty after folding reads `draft`.
fn draft_name(reference: &str) -> String {
    let mut stem = String::new();
    let mut gap = false;
    for ch in reference.chars() {
        if ch.is_ascii_alphanumeric() || ch == '-' {
            stem.push(ch);
            gap = false;
        } else if !gap && !stem.is_empty() {
            stem.push('_');
            gap = true;
        }
    }
    while stem.ends_with('_') {
        stem.pop();
    }
    if stem.is_empty() {
        stem.push_str("draft");
    }
    format!("{stem}.md")
}

/// The draft file for one decision ref, or `None` with no usable
/// state base.
pub fn path_for(reference: &str, env: &Env) -> Option<PathBuf> {
    Some(
        state_base(env)?
            .join(DRAFTS_DIRNAME)
            .join(draft_name(reference)),
    )
}

/// Load one draft: the kept text, or `None` when no draft waits. A
/// missing file reads as no draft; an unreadable one does too, so a
/// lost draft never blocks the box.
pub fn load(reference: &str, env: &Env) -> Option<String> {
    let bytes = std::fs::read(path_for(reference, env)?).ok()?;
    Some(String::from_utf8_lossy(&bytes).into_owned())
}

/// Save one draft atomically: the directory is created owner-only,
/// the text goes to a temp file in the same directory (owner-only)
/// and the rename makes the save all-or-nothing. Only the typed
/// text lands: no ref, no paths, no personal data.
pub fn save(reference: &str, env: &Env, text: &str) -> io::Result<()> {
    let path = path_for(reference, env)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "no draft base"))?;
    let dir = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "no draft parent"))?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(dir)?;
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)?;
    }
    let stem = draft_name(reference);
    let stem = stem.strip_suffix(".md").unwrap_or(&stem);
    let mut tmp = dir.join(format!(".{stem}.tmp"));
    // A stale temp file from a killed save never blocks: one
    // process-suffixed retry always lands beside it.
    if tmp.exists() {
        tmp = dir.join(format!(".{stem}-{}.tmp", std::process::id()));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        std::fs::OpenOptions::new()
            .write(true)
            .create(true)
            .truncate(true)
            .mode(0o600)
            .open(&tmp)?
            .write_all_text(text)?;
    }
    #[cfg(not(unix))]
    {
        std::fs::write(&tmp, text)?;
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&tmp, std::fs::Permissions::from_mode(0o600))?;
    }
    std::fs::rename(&tmp, &path)?;
    Ok(())
}

/// Delete one draft: a missing file deletes to success, so a retry
/// after a posted answer never fails on its own earlier delete.
pub fn delete(reference: &str, env: &Env) {
    if let Some(path) = path_for(reference, env) {
        let _ = std::fs::remove_file(path);
    }
}

/// The one writer trait the temp-file write above needs: `write`
/// plus `flush`, so the save reads like the copy path it mirrors.
#[allow(dead_code)]
trait WriteAllText {
    fn write_all_text(&mut self, text: &str) -> io::Result<()>;
}

impl WriteAllText for std::fs::File {
    fn write_all_text(&mut self, text: &str) -> io::Result<()> {
        use std::io::Write;
        self.write_all(text.as_bytes())?;
        self.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env_in(dir: &std::path::Path) -> Env {
        Env {
            korapy_state: Some(dir.to_string_lossy().into_owned()),
            xdg_state_home: None,
            home: None,
        }
    }

    fn tempdir() -> PathBuf {
        let base = std::env::temp_dir().join(format!("korapy-tui-drafts-{}", std::process::id()));
        let dir = base.join(format!(
            "t{}",
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .map(|d| d.as_nanos())
                .unwrap_or(0)
        ));
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn draft_names_never_escape_the_directory() {
        assert_eq!(draft_name("repo-a#38"), "repo-a_38.md");
        assert_eq!(draft_name("owner/repo#7"), "owner_repo_7.md");
        assert_eq!(draft_name("../../etc"), "etc.md");
        assert_eq!(draft_name(""), "draft.md");
        assert_eq!(draft_name("###"), "draft.md");
    }

    #[test]
    fn round_trip_saves_loads_and_deletes() {
        let dir = tempdir();
        let env = env_in(&dir);
        assert_eq!(load("repo-a#38", &env), None);
        save("repo-a#38", &env, "hold on\ntwo lines").unwrap();
        assert_eq!(
            load("repo-a#38", &env).as_deref(),
            Some("hold on\ntwo lines")
        );
        // A sibling ref reads nothing: drafts never leak across tickets.
        assert_eq!(load("repo-a#39", &env), None);
        delete("repo-a#38", &env);
        assert_eq!(load("repo-a#38", &env), None);
        // Deleting twice still succeeds.
        delete("repo-a#38", &env);
    }

    #[cfg(unix)]
    #[test]
    fn draft_file_and_dir_stay_owner_only() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempdir();
        let env = env_in(&dir);
        save("repo-a#38", &env, "words").unwrap();
        let path = path_for("repo-a#38", &env).unwrap();
        assert_eq!(
            std::fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(
            std::fs::metadata(path.parent().unwrap())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o700
        );
    }

    #[test]
    fn no_usable_base_reads_no_draft() {
        let env = Env {
            korapy_state: Some("relative/path".to_string()),
            xdg_state_home: None,
            home: None,
        };
        assert_eq!(path_for("repo-a#38", &env), None);
        assert_eq!(load("repo-a#38", &env), None);
    }

    #[test]
    fn xdg_state_home_carries_the_korapy_suffix() {
        let dir = tempdir();
        let env = Env {
            korapy_state: None,
            xdg_state_home: Some(dir.to_string_lossy().into_owned()),
            home: None,
        };
        let path = path_for("repo-a#38", &env).unwrap();
        assert!(path.starts_with(dir.join(STATE_SUFFIX).join(DRAFTS_DIRNAME)));
    }
}
