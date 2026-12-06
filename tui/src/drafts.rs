//! The answer-flow drafts: what the maintainer typed, kept locally.
//!
//! A failed post, a closed terminal or an `Esc` keeps the typed
//! discuss or answer text, and the next open of the same box
//! restores it with a `draft restored` line; the draft is deleted
//! when the post lands. Each box kind keeps its own file under the
//! TUI state directory (`<state>/tui-drafts/<ref>.answer.md` and
//! `<ref>.discuss.md`, mode 0600, dir 0700), so a failed question
//! never restores as an answer and back: the files carry only the
//! typed text (no paths, no personal data), never the answer's only
//! copy (the ticket comment is the answer; the draft only the
//! unsent words). A file written before the split (`<ref>.md`,
//! with no kind) still loads as an answer draft, then deletes with
//! it. Reads and writes run in `main` through the effects; `update`
//! stays pure over `Env`.

use std::io;
use std::path::PathBuf;

/// The draft directory name under the state base: one file per
/// decision ref and box kind lives here.
pub const DRAFTS_DIRNAME: &str = "tui-drafts";

/// Which box a draft belongs to: the discuss and answer boxes keep
/// separate files per ref, so a failed question never restores as
/// an answer (and back) after an `Esc`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DraftKind {
    /// The `d` box: posts a question under its own marker and keeps
    /// `needs-decision`.
    Discuss,
    /// The `o` box: answers with free text.
    Answer,
}

impl DraftKind {
    /// The filename suffix for one kind: the keyed file reads
    /// `<stem>.<suffix>.md` beside the legacy unkeyed `<stem>.md`.
    fn suffix(self) -> &'static str {
        match self {
            DraftKind::Discuss => "discuss",
            DraftKind::Answer => "answer",
        }
    }
}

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

/// The state base, mirroring `paths.state_dir`: the absolute
/// `KORAPY_STATE` value used as given, else the absolute
/// `XDG_STATE_HOME` value plus `korapy`, else
/// `~/.local/state/korapy`. A set-but-unusable override reads as no
/// base instead of falling through: Python reports it as a
/// configuration error, and the TUI must never read or write a
/// directory the configuration never named. An empty override
/// counts as unset and falls through, like `paths._override`.
fn state_base(env: &Env) -> Option<PathBuf> {
    if override_refused(env) {
        return None;
    }
    if let Some(dir) = absolute_override(env.korapy_state.as_deref(), env.home.as_deref()) {
        return Some(dir);
    }
    if let Some(base) = absolute_xdg(env.xdg_state_home.as_deref()) {
        return Some(base.join(STATE_SUFFIX));
    }
    let home = env.home.as_deref()?;
    if home.is_empty() {
        return None;
    }
    let mut base = PathBuf::from(home);
    if base.is_relative() {
        return None;
    }
    base.push(STATE_DEFAULT_DIR);
    base.push(STATE_SUFFIX);
    Some(base)
}

/// The absolute override path in `value`, or `None` when unset,
/// empty or relative. Mirrors `paths._override`: `~` and `~/...`
/// expand against HOME, `~user/...` against that user's home, then
/// the result must be absolute; the result is normalized like
/// `os.path.normpath`, so `/a/b/../c` reads as `/a/c` on both
/// sides and the byte-identical-path claim holds.
fn absolute_override(value: Option<&str>, home: Option<&str>) -> Option<PathBuf> {
    let raw = value?;
    if raw.is_empty() {
        return None;
    }
    let expanded = expand_user(raw, home)?;
    if !expanded.starts_with('/') {
        return None;
    }
    Some(normalize_absolute(&expanded))
}

/// The absolute XDG base in `value`, or `None` when unset, empty or
/// relative. Mirrors `paths._xdg_base`: the XDG value itself is
/// never tilde-expanded, so a relative value (including `~/...`,
/// which is relative until expanded) is ignored and the caller
/// falls back to the HOME default. An absolute value is normalized
/// like `os.path.normpath`.
fn absolute_xdg(value: Option<&str>) -> Option<PathBuf> {
    let raw = value?;
    if raw.is_empty() {
        return None;
    }
    if !raw.starts_with('/') {
        return None;
    }
    Some(normalize_absolute(raw))
}

/// Expand a leading `~`, `~/...` or `~user/...` like
/// `os.path.expanduser`: a bare `~` names HOME, `~user` names that
/// user's home (unknown users read as unusable, matching the
/// `PathError` side which never resolves them to an absolute
/// path). Anything else passes through unchanged.
fn expand_user(raw: &str, home: Option<&str>) -> Option<String> {
    if !raw.starts_with('~') {
        return Some(raw.to_string());
    }
    if raw == "~" || raw.starts_with("~/") {
        let home = home?;
        if home.is_empty() {
            return None;
        }
        return Some(raw.replacen('~', home, 1));
    }
    let end = raw.find('/').unwrap_or(raw.len());
    let user = &raw[1..end];
    let rest = &raw[end..];
    let dir = user_home(user)?;
    Some(format!("{dir}{rest}"))
}

/// Look up one user's home directory, or `None` when unknown.
#[cfg(unix)]
fn user_home(user: &str) -> Option<String> {
    use std::ffi::CString;
    let name = CString::new(user).ok()?;
    // SAFETY: `getpwnam` reads the user database for a name and
    // has no other effects; the returned pointer is checked for
    // null before use and never freed.
    let entry = unsafe { libc::getpwnam(name.as_ptr()) };
    if entry.is_null() {
        return None;
    }
    let dir = unsafe { (*entry).pw_dir };
    if dir.is_null() {
        return None;
    }
    // SAFETY: `pw_dir` is a null-terminated C string owned by the
    // user database; it is read, never freed.
    let dir = unsafe { std::ffi::CStr::from_ptr(dir) };
    Some(dir.to_string_lossy().into_owned())
}

/// The non-Unix fallback: no user database, so `~user` is unusable.
#[cfg(not(unix))]
fn user_home(_user: &str) -> Option<String> {
    None
}

/// Collapse an absolute path lexically like `os.path.normpath`:
/// duplicate slashes collapse, `.` drops out, `..` pops the last
/// part (never above the root), and a trailing slash goes away
/// (the root stays `/`).
fn normalize_absolute(path: &str) -> PathBuf {
    let mut parts: Vec<&str> = Vec::new();
    for comp in path.split('/') {
        match comp {
            "" | "." => {}
            ".." => {
                parts.pop();
            }
            c => parts.push(c),
        }
    }
    let mut out = String::from("/");
    out.push_str(&parts.join("/"));
    PathBuf::from(out)
}

/// Whether `KORAPY_STATE` is set but unusable: present and
/// non-empty, yet neither absolute nor expandable against HOME.
/// Python raises `PathError` for the same input; the TUI resolves
/// to no base instead, so both sides agree never to use a
/// directory the configuration never named.
fn override_refused(env: &Env) -> bool {
    matches!(env.korapy_state.as_deref(), Some(raw) if !raw.is_empty())
        && absolute_override(env.korapy_state.as_deref(), env.home.as_deref()).is_none()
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

/// The draft file for one decision ref and box kind, or `None`
/// with no usable state base.
pub fn path_for(reference: &str, kind: DraftKind, env: &Env) -> Option<PathBuf> {
    let stem = draft_name(reference);
    let stem = stem.strip_suffix(".md").unwrap_or(&stem);
    Some(
        state_base(env)?
            .join(DRAFTS_DIRNAME)
            .join(format!("{stem}.{}.md", kind.suffix())),
    )
}

/// The unkeyed draft file for one decision ref, or `None` with no
/// usable state base: files written before the box-kind split
/// carry no kind and migrate as answer drafts.
fn legacy_path_for(reference: &str, env: &Env) -> Option<PathBuf> {
    Some(
        state_base(env)?
            .join(DRAFTS_DIRNAME)
            .join(draft_name(reference)),
    )
}

/// Load one draft: the kept text, or `None` when no draft waits. An
/// answer load also reads the unkeyed file from before the split,
/// so existing words survive the migration; a discuss load never
/// does, so a kept question cannot come back as an answer. A
/// missing file reads as no draft; an unreadable one does too, so
/// a lost draft never blocks the box.
pub fn load(reference: &str, kind: DraftKind, env: &Env) -> Option<String> {
    if let Some(path) = path_for(reference, kind, env) {
        if let Ok(bytes) = std::fs::read(path) {
            return Some(String::from_utf8_lossy(&bytes).into_owned());
        }
    }
    if matches!(kind, DraftKind::Answer) {
        let bytes = std::fs::read(legacy_path_for(reference, env)?).ok()?;
        return Some(String::from_utf8_lossy(&bytes).into_owned());
    }
    None
}

/// Save one draft atomically: the directory is created owner-only,
/// the text goes to a temp file in the same directory (owner-only)
/// and the rename makes the save all-or-nothing. Only the typed
/// text lands: no ref, no paths, no personal data.
pub fn save(reference: &str, kind: DraftKind, env: &Env, text: &str) -> io::Result<()> {
    let path = path_for(reference, kind, env)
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
    let stem = format!("{stem}.{}", kind.suffix());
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
/// after a posted answer never fails on its own earlier delete. An
/// answer delete also removes the unkeyed file from before the
/// split, which migrates as an answer draft; a discuss delete
/// leaves it alone, so answering never drops a kept answer.
pub fn delete(reference: &str, kind: DraftKind, env: &Env) {
    if let Some(path) = path_for(reference, kind, env) {
        let _ = std::fs::remove_file(path);
    }
    if matches!(kind, DraftKind::Answer) {
        if let Some(legacy) = legacy_path_for(reference, env) {
            let _ = std::fs::remove_file(legacy);
        }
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
        assert_eq!(load("repo-a#38", DraftKind::Answer, &env), None);
        save("repo-a#38", DraftKind::Answer, &env, "hold on\ntwo lines").unwrap();
        assert_eq!(
            load("repo-a#38", DraftKind::Answer, &env).as_deref(),
            Some("hold on\ntwo lines")
        );
        // A sibling ref reads nothing: drafts never leak across tickets.
        assert_eq!(load("repo-a#39", DraftKind::Answer, &env), None);
        delete("repo-a#38", DraftKind::Answer, &env);
        assert_eq!(load("repo-a#38", DraftKind::Answer, &env), None);
        // Deleting twice still succeeds.
        delete("repo-a#38", DraftKind::Answer, &env);
    }

    #[test]
    fn discuss_and_answer_drafts_keep_to_their_own_files() {
        // A failed question never restores as an answer (and back):
        // each box kind reads only its own file.
        let dir = tempdir();
        let env = env_in(&dir);
        save("repo-a#38", DraftKind::Discuss, &env, "why not both?").unwrap();
        save("repo-a#38", DraftKind::Answer, &env, "ship it").unwrap();
        assert_ne!(
            path_for("repo-a#38", DraftKind::Discuss, &env),
            path_for("repo-a#38", DraftKind::Answer, &env),
        );
        assert_eq!(
            load("repo-a#38", DraftKind::Discuss, &env).as_deref(),
            Some("why not both?")
        );
        assert_eq!(
            load("repo-a#38", DraftKind::Answer, &env).as_deref(),
            Some("ship it")
        );
        // Posting the answer drops the answer draft and the legacy
        // file, never the kept question.
        delete("repo-a#38", DraftKind::Answer, &env);
        assert_eq!(load("repo-a#38", DraftKind::Answer, &env), None);
        assert_eq!(
            load("repo-a#38", DraftKind::Discuss, &env).as_deref(),
            Some("why not both?")
        );
        // Posting the question drops only the question draft.
        delete("repo-a#38", DraftKind::Discuss, &env);
        assert_eq!(load("repo-a#38", DraftKind::Discuss, &env), None);
    }

    #[test]
    fn an_unkeyed_file_migrates_as_an_answer_draft() {
        // Files written before the box-kind split carry no kind: an
        // answer open restores them, a discuss open never does, and
        // posting the answer deletes the legacy file with the draft.
        let dir = tempdir();
        let env = env_in(&dir);
        let legacy = legacy_path_for("repo-a#38", &env).unwrap();
        std::fs::create_dir_all(legacy.parent().unwrap()).unwrap();
        std::fs::write(&legacy, "kept words").unwrap();
        assert_eq!(
            load("repo-a#38", DraftKind::Answer, &env).as_deref(),
            Some("kept words")
        );
        assert_eq!(load("repo-a#38", DraftKind::Discuss, &env), None);
        delete("repo-a#38", DraftKind::Answer, &env);
        assert!(!legacy.exists(), "the answer post deletes the legacy file");
        assert_eq!(load("repo-a#38", DraftKind::Answer, &env), None);
    }

    #[cfg(unix)]
    #[test]
    fn draft_file_and_dir_stay_owner_only() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempdir();
        let env = env_in(&dir);
        save("repo-a#38", DraftKind::Answer, &env, "words").unwrap();
        let path = path_for("repo-a#38", DraftKind::Answer, &env).unwrap();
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
        assert_eq!(path_for("repo-a#38", DraftKind::Answer, &env), None);
        assert_eq!(path_for("repo-a#38", DraftKind::Discuss, &env), None);
        assert_eq!(load("repo-a#38", DraftKind::Answer, &env), None);
        assert_eq!(load("repo-a#38", DraftKind::Discuss, &env), None);
    }

    #[test]
    fn state_base_mirrors_the_python_resolver() {
        // `KORAPY_STATE` wins as given, with `~` expanded against
        // HOME, exactly like `paths.state_dir`.
        let env = Env {
            korapy_state: Some("~/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env).unwrap(), PathBuf::from("/h/me/state"),);
        // A bare `~` names HOME itself.
        let env = Env {
            korapy_state: Some("~".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env).unwrap(), PathBuf::from("/h/me"));
        // A relative override is refused outright, never fallen
        // through to XDG: Python raises `PathError` for the same
        // input, and neither side may use a directory the
        // configuration never named.
        let env = Env {
            korapy_state: Some("relative/state".to_string()),
            xdg_state_home: Some("/x/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env), None);
        assert_eq!(path_for("repo-a#38", DraftKind::Answer, &env), None);
        assert_eq!(path_for("repo-a#38", DraftKind::Discuss, &env), None);
        // An empty override counts as unset and falls through, like
        // `paths._override`.
        let env = Env {
            korapy_state: Some(String::new()),
            xdg_state_home: Some("/x/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env).unwrap(), PathBuf::from("/x/state/korapy"),);
        // An XDG value with a leading tilde is ignored, never
        // expanded: `paths._xdg_base` only accepts an absolute
        // value, so `~/s` falls back to HOME on both sides.
        let env = Env {
            xdg_state_home: Some("~/s".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            state_base(&env).unwrap(),
            PathBuf::from("/h/me/.local/state/korapy"),
        );
        // A `..` part normalizes away, like `os.path.normpath`,
        // so both sides build the same bytes.
        let env = Env {
            korapy_state: Some("/a/b/../c".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env).unwrap(), PathBuf::from("/a/c"));
        // An unknown `~user` override is refused, never resolved
        // against the cwd: the Python side never turns it into an
        // absolute path either.
        let env = Env {
            korapy_state: Some("~no-such-user-korapy/state".to_string()),
            xdg_state_home: Some("/x/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(state_base(&env), None);
        // No HOME means no base, never a relative surprise.
        assert_eq!(state_base(&Env::default()), None);
    }

    #[test]
    fn exact_paths_match_the_python_resolver() {
        // The literals `tests/test_tui_contract.py` pins on the
        // Python side: both resolvers build byte-identical paths
        // for the same environment and decision ref.
        let env = Env {
            korapy_state: Some("/o/state".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/o/state/tui-drafts/repo-a_38.answer.md")
        );
        assert_eq!(
            path_for("repo-a#38", DraftKind::Discuss, &env).unwrap(),
            PathBuf::from("/o/state/tui-drafts/repo-a_38.discuss.md")
        );
        let env = Env {
            korapy_state: Some("~/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/h/me/state/tui-drafts/repo-a_38.answer.md")
        );
        let env = Env {
            xdg_state_home: Some("/x/state".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/x/state/korapy/tui-drafts/repo-a_38.answer.md")
        );
        let env = Env {
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/h/me/.local/state/korapy/tui-drafts/repo-a_38.answer.md")
        );
        let env = Env {
            korapy_state: Some("/a/b/../c".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/a/c/tui-drafts/repo-a_38.answer.md")
        );
        let env = Env {
            xdg_state_home: Some("~/s".to_string()),
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("repo-a#38", DraftKind::Answer, &env).unwrap(),
            PathBuf::from("/h/me/.local/state/korapy/tui-drafts/repo-a_38.answer.md")
        );
    }

    #[test]
    fn xdg_state_home_carries_the_korapy_suffix() {
        let dir = tempdir();
        let env = Env {
            korapy_state: None,
            xdg_state_home: Some(dir.to_string_lossy().into_owned()),
            home: None,
        };
        let path = path_for("repo-a#38", DraftKind::Answer, &env).unwrap();
        assert!(path.starts_with(dir.join(STATE_SUFFIX).join(DRAFTS_DIRNAME)));
    }
}
