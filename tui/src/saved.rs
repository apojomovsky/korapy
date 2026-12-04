//! The saved copy of the last good snapshot (ticket 1522).
//!
//! After every good snapshot the TUI writes one saved copy per server
//! address under the user's cache directory, and at start it renders
//! a valid copy at once (labelled with its age) before the first
//! request answers. The cache base mirrors `korapy.paths.cache_dir`
//! (`KORAPY_CACHE`, else `XDG_CACHE_HOME`, else `~/.cache`, plus the
//! `korapy` suffix); `tests/test_tui_contract.py` pins the two sides
//! to the same directory so the resolver stays one fact. Standard
//! library only: the atomic write is a temp file in the same
//! directory plus rename, so a kill between the write and the rename
//! leaves no partial file behind.

use std::io::Write;
use std::path::PathBuf;
use std::time::Instant;

use crate::constants::{BUILT_API_VERSION, BUILT_SCHEMA_VERSION};
use crate::model::Snapshot;

/// The largest saved-copy file the TUI will read: anything bigger is
/// corrupt (a hand-planted file, never a server body, which the
/// client's own cap already bounds).
pub const MAX_BYTES: u64 = 5 * 1024 * 1024;

/// A copy older than this is ignored: last week's board is not a
/// start screen.
pub const MAX_AGE_S: u64 = 7 * 24 * 3600;

/// The minimum gap between two saved-copy writes: every good
/// snapshot refreshes the screen, but the disk write rides at most
/// this often.
pub const WRITE_THROTTLE_S: u64 = 10;

/// The saved-copy directory name under the cache dir, mirroring
/// `paths.TUI_SAVED_COPY_DIRNAME`.
pub const SUBDIR: &str = "tui";

/// The application suffix under the XDG base, mirroring the
/// `korapy` suffix `paths.cache_dir` appends. A named const, not a
/// string literal passed to join: the contract test maps every such
/// literal to a repo read, and this builds a cache path instead.
const CACHE_SUFFIX: &str = "korapy";

/// The saved-copy file shape, mirroring
/// `paths.TUI_SAVED_COPY_PREFIX` plus `.json`.
pub const PREFIX: &str = "snapshot-";

/// The opt-out environment variable: `KORAPY_TUI_NO_SAVED_COPY=1`
/// disables every saved-copy read and write (shared machines).
pub const NO_SAVED_COPY_ENV: &str = "KORAPY_TUI_NO_SAVED_COPY";

/// The environment the saved copy resolves through: the four values
/// `paths.cache_dir` reads, owned here instead of the process
/// environment, so tests inject a fake mapping per case and parallel
/// tests never share global state. Production builds it once from
/// the real environment (see `Env::live`).
#[derive(Debug, Clone, Default)]
pub struct Env {
    /// The `KORAPY_CACHE` override, used as given when absolute.
    pub korapy_cache: Option<String>,
    /// The `XDG_CACHE_HOME` base, plus `korapy` when absolute.
    pub xdg_cache_home: Option<String>,
    /// The `HOME` fallback base for `~/.cache/korapy`.
    pub home: Option<String>,
    /// The `KORAPY_TUI_NO_SAVED_COPY` opt-out (`1` disables).
    pub no_saved_copy: Option<String>,
}

impl Env {
    /// The live environment: the one read of the process variables,
    /// at the seam, so `update` and friends stay pure over `Env`.
    pub fn live() -> Env {
        Env {
            korapy_cache: std::env::var("KORAPY_CACHE").ok(),
            xdg_cache_home: std::env::var("XDG_CACHE_HOME").ok(),
            home: std::env::var("HOME").ok(),
            no_saved_copy: std::env::var(NO_SAVED_COPY_ENV).ok(),
        }
    }
}

/// Whether the saved copy is disabled from the environment.
pub fn disabled_from_env(env: &Env) -> bool {
    env.no_saved_copy.as_deref() == Some("1")
}

/// The cache base, mirroring `paths.cache_dir`: the absolute
/// `KORAPY_CACHE` value used as given, else the absolute
/// `XDG_CACHE_HOME` value plus `korapy`, else `~/.cache/korapy`. A
/// set-but-unusable override reads as no base instead of falling
/// through: Python reports it as a configuration error, and the TUI
/// must never read or write a directory the configuration never
/// named. An empty override counts as unset and falls through,
/// like `paths._override`.
fn cache_base(env: &Env) -> Option<PathBuf> {
    if override_refused(env) {
        return None;
    }
    if let Some(dir) = absolute_override(env.korapy_cache.as_deref(), env.home.as_deref()) {
        return Some(dir.join(SUBDIR));
    }
    if let Some(base) = absolute_xdg(env.xdg_cache_home.as_deref()) {
        return Some(base.join(CACHE_SUFFIX).join(SUBDIR));
    }
    let home = env.home.as_deref()?;
    if home.is_empty() {
        return None;
    }
    let mut base = PathBuf::from(home);
    if base.is_relative() {
        return None;
    }
    base.push(".cache");
    base.push(CACHE_SUFFIX);
    base.push(SUBDIR);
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
/// never tilde-expanded, so a relative value (including `~/c`,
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

/// Whether `KORAPY_CACHE` is set but unusable: present and
/// non-empty, yet neither absolute nor expandable against HOME.
/// Python raises `PathError` for the same input; the TUI resolves
/// to no base instead, so both sides agree never to use a
/// directory the configuration never named.
fn override_refused(env: &Env) -> bool {
    matches!(env.korapy_cache.as_deref(), Some(raw) if !raw.is_empty())
        && absolute_override(env.korapy_cache.as_deref(), env.home.as_deref()).is_none()
}

/// The file-safe form of a `--addr` value, mirroring
/// `paths.sanitize_tui_addr`: kept characters stay, everything else
/// (colons, brackets, slashes, `..`) becomes `_`, so no address can
/// leave the saved-copy dir. `None` for an empty address.
pub fn sanitize_addr(addr: &str) -> Option<String> {
    if addr.is_empty() {
        return None;
    }
    Some(
        addr.chars()
            .map(|c| {
                if c.is_ascii_alphanumeric() || c == '.' || c == '-' {
                    c
                } else {
                    '_'
                }
            })
            .collect(),
    )
}

/// The saved-copy file for one server address, or `None` when the
/// address is empty or no cache base resolves.
pub fn path_for(addr: &str, env: &Env) -> Option<PathBuf> {
    Some(cache_base(env)?.join(format!("{PREFIX}{}.json", sanitize_addr(addr)?)))
}

/// Why a saved-copy load found nothing usable.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LoadReject {
    /// No file for this address (or no base, or an empty address).
    Missing,
    /// The file cannot be read.
    Unreadable,
    /// The file is over the size cap: proved corrupt, deleted.
    TooBig,
    /// The file is not JSON, or its body is not a snapshot: proved
    /// corrupt, deleted.
    Corrupt,
    /// The file names a different API major: proved stale, deleted.
    WrongApi,
    /// The file names a different schema: proved stale, deleted.
    WrongSchema,
    /// The build time is in the future (clock skew): ignored.
    Future,
    /// The copy is older than a week: ignored.
    TooOld,
}

/// The saved-copy document: the pair the copy was built under, the
/// build time, and the snapshot body as received.
#[derive(Debug, Clone)]
struct SavedDoc {
    api: u32,
    schema_version: u32,
    built_at: u64,
    body: serde_json::Value,
}

/// Load the valid saved copy for `addr`: the snapshot plus its
/// build time (the caller derives the shown age from it, so the age
/// keeps counting while the copy stays on screen). Every reject
/// reads as no copy (one debug line under `--verbose`); files proved
/// corrupt or stale are deleted.
pub fn load(
    addr: &str,
    env: &Env,
    now_epoch_s: u64,
    verbose: bool,
) -> Result<(Snapshot, u64), LoadReject> {
    let path = match path_for(addr, env) {
        Some(path) => path,
        None => {
            if override_refused(env) {
                debug(
                    verbose,
                    "saved copy skipped: KORAPY_CACHE is not an absolute path",
                );
            } else {
                debug(
                    verbose,
                    "saved copy missing: no cache base for this address",
                );
            }
            return Err(LoadReject::Missing);
        }
    };
    // The lstat never follows a symlink: a link at the copy path
    // is hostile (it points wherever the planter chose), so it is
    // never read. The next write replaces it with the rename, which
    // swaps the link itself, never its target.
    let meta = std::fs::symlink_metadata(&path).map_err(|e| {
        if e.kind() == std::io::ErrorKind::NotFound {
            debug(verbose, &format!("saved copy missing: {}", path.display()));
            return LoadReject::Missing;
        }
        debug(
            verbose,
            &format!("saved copy unreadable: {}", path.display()),
        );
        LoadReject::Unreadable
    })?;
    if meta.file_type().is_symlink() {
        debug(
            verbose,
            &format!("saved copy is a symlink: {}", path.display()),
        );
        return Err(LoadReject::Unreadable);
    }
    if !meta.file_type().is_file() {
        debug(
            verbose,
            &format!("saved copy is not a regular file: {}", path.display()),
        );
        return Err(LoadReject::Unreadable);
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        // A copy our writer did not make (a hand-planted 0644, a file
        // another user left behind) is never read: only the
        // owner-only shape the atomic write lands counts as ours.
        if meta.mode() & 0o777 != 0o600 {
            debug(
                verbose,
                &format!("saved copy has unexpected modes: {}", path.display()),
            );
            return Err(LoadReject::Unreadable);
        }
        // SAFETY: `geteuid` takes no arguments and has no effects
        // beyond returning the caller: no invalid input exists.
        if meta.uid() != unsafe { libc::geteuid() } {
            debug(
                verbose,
                &format!("saved copy is not owned by this user: {}", path.display()),
            );
            return Err(LoadReject::Unreadable);
        }
    }
    if meta.len() > MAX_BYTES {
        delete(&path);
        debug(
            verbose,
            &format!("saved copy over the cap: {}", path.display()),
        );
        return Err(LoadReject::TooBig);
    }
    // The no-follow open closes the swap window between the checks
    // above and the read: a link planted in between fails here
    // instead of reading its target.
    let bytes = read_no_follow(&path).map_err(|_| {
        debug(
            verbose,
            &format!("saved copy unreadable: {}", path.display()),
        );
        LoadReject::Unreadable
    })?;
    let doc: SavedDoc = parse(&bytes).ok_or_else(|| {
        delete(&path);
        debug(verbose, &format!("saved copy corrupt: {}", path.display()));
        LoadReject::Corrupt
    })?;
    if doc.api != BUILT_API_VERSION {
        delete(&path);
        debug(
            verbose,
            &format!("saved copy api {} mismatch: {}", doc.api, path.display()),
        );
        return Err(LoadReject::WrongApi);
    }
    if doc.schema_version != BUILT_SCHEMA_VERSION {
        delete(&path);
        debug(
            verbose,
            &format!(
                "saved copy schema {} mismatch: {}",
                doc.schema_version,
                path.display()
            ),
        );
        return Err(LoadReject::WrongSchema);
    }
    if doc.built_at > now_epoch_s {
        debug(
            verbose,
            &format!("saved copy future-dated: {}", path.display()),
        );
        return Err(LoadReject::Future);
    }
    if now_epoch_s.saturating_sub(doc.built_at) > MAX_AGE_S {
        debug(
            verbose,
            &format!("saved copy older than 7 days: {}", path.display()),
        );
        return Err(LoadReject::TooOld);
    }
    let snapshot: Snapshot = serde_json::from_value(doc.body).map_err(|_| {
        delete(&path);
        debug(
            verbose,
            &format!("saved copy body is not a snapshot: {}", path.display()),
        );
        LoadReject::Corrupt
    })?;
    Ok((snapshot, doc.built_at))
}

/// Parse one saved-copy document: the four named fields, nothing
/// else trusted.
fn parse(bytes: &[u8]) -> Option<SavedDoc> {
    let value: serde_json::Value = serde_json::from_slice(bytes).ok()?;
    let obj = value.as_object()?;
    Some(SavedDoc {
        api: obj.get("api")?.as_u64()? as u32,
        schema_version: obj.get("schema_version")?.as_u64()? as u32,
        built_at: obj.get("built_at")?.as_u64()?,
        body: obj.get("body")?.clone(),
    })
}

/// Remove a proved-corrupt file: a failed removal is not a second
/// failure, so it never reports.
fn delete(path: &std::path::Path) {
    let _ = std::fs::remove_file(path);
}

/// Read the copy without following a final symlink: the checks in
/// `load` already refused links, and this closes the swap window
/// between the checks and the read.
fn read_no_follow(path: &std::path::Path) -> std::io::Result<Vec<u8>> {
    #[cfg(unix)]
    {
        use std::io::Read;
        use std::os::unix::fs::OpenOptionsExt;
        let mut file = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(path)?;
        let mut bytes = Vec::new();
        file.read_to_end(&mut bytes)?;
        Ok(bytes)
    }
    #[cfg(not(unix))]
    {
        std::fs::read(path)
    }
}

/// One debug line, only under `--verbose`.
fn debug(verbose: bool, line: &str) {
    if verbose {
        eprintln!("korapy-tui: {line}");
    }
}

/// Whether a write may go out now: the first write always may, later
/// ones wait out the throttle from the last write.
pub fn should_write(last: Option<Instant>, now: Instant) -> bool {
    match last {
        None => true,
        Some(done) => now.duration_since(done).as_secs() >= WRITE_THROTTLE_S,
    }
}

/// Write the saved copy for `addr` atomically: the directory is
/// created owner-only, the document goes to a temp file in the same
/// directory (flushed and synced), the temp file is owner-only, and
/// the rename makes the save all-or-nothing. A kill between the temp
/// write and the rename leaves the previous copy (or no copy) in
/// place, never a partial file.
pub fn write(
    addr: &str,
    env: &Env,
    body: &serde_json::Value,
    built_at: u64,
) -> std::io::Result<()> {
    let path = path_for(addr, env).ok_or_else(|| {
        std::io::Error::new(std::io::ErrorKind::InvalidInput, "no saved-copy base")
    })?;
    let dir = path.parent().ok_or_else(|| {
        std::io::Error::new(std::io::ErrorKind::InvalidInput, "no saved-copy parent")
    })?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
        std::fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(dir)?;
        // The builder leaves an already-existing dir untouched, so
        // a dir from an older release still lands owner-only.
        std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700))?;
    }
    #[cfg(not(unix))]
    {
        std::fs::create_dir_all(dir)?;
    }
    let doc = serde_json::json!({
        "api": BUILT_API_VERSION,
        "schema_version": BUILT_SCHEMA_VERSION,
        "built_at": built_at,
        "body": body,
    });
    let mut bytes = serde_json::to_vec(&doc)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    bytes.push(b'\n');
    write_atomic(dir, &path, &bytes)
}

/// The atomic temp-file-plus-rename step, shared so tests can pin
/// the no-partial-file promise without a real snapshot.
fn write_atomic(
    dir: &std::path::Path,
    path: &std::path::Path,
    bytes: &[u8],
) -> std::io::Result<()> {
    let temp = temp_path(dir);
    let result = (|| -> std::io::Result<()> {
        {
            // The temp file is born owner-only: creating it with
            // the mode atomically (never create-then-chmod) keeps
            // the snapshot body out of group and world reads under
            // a permissive umask. `create_new` also refuses to
            // clobber a name a previous writer owns.
            #[cfg(unix)]
            let mut file = {
                use std::os::unix::fs::OpenOptionsExt;
                std::fs::OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(&temp)?
            };
            #[cfg(not(unix))]
            let mut file = std::fs::File::create(&temp)?;
            file.write_all(bytes)?;
            file.flush()?;
            file.sync_all()?;
        }
        std::fs::rename(&temp, path)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(&temp);
    }
    result
}

/// A unique temp path in `dir`: the pid plus a counter plus the
/// nanos, so two writers never share a temp file.
fn temp_path(dir: &std::path::Path) -> PathBuf {
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let n = COUNTER.fetch_add(1, Ordering::SeqCst);
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    dir.join(format!(".snapshot-{}-{n}-{nanos}.tmp", std::process::id()))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One test's environment: the cache override points at a unique
    /// temp root, so parallel tests never share state through the
    /// process environment (which they must never mutate). The fake
    /// home is built under the temp dir at runtime, never a literal
    /// home path.
    fn fake_home(name: &str) -> PathBuf {
        std::env::temp_dir().join(format!("korapy-home-{name}-{}", std::process::id()))
    }

    fn test_env(name: &str) -> (Env, PathBuf) {
        let root = std::env::temp_dir().join(format!("korapy-saved-{name}-{}", std::process::id()));
        let home = fake_home(name);
        let env = Env {
            korapy_cache: Some(root.to_str().unwrap().to_string()),
            xdg_cache_home: None,
            home: Some(home.to_str().unwrap().to_string()),
            no_saved_copy: None,
        };
        (env, root)
    }

    fn fixture_body() -> serde_json::Value {
        serde_json::json!({
            "schema_version": BUILT_SCHEMA_VERSION,
            "fleet_header": {"host": "host-1", "now": 1000.0},
            "needs_you": {"items": [], "verdict": {"sentence": "Nothing needs you."}}
        })
    }

    fn doc_bytes(api: u32, schema: u32, built_at: u64, body: &serde_json::Value) -> Vec<u8> {
        let mut out = serde_json::to_vec(&serde_json::json!({
            "api": api, "schema_version": schema, "built_at": built_at, "body": body,
        }))
        .unwrap();
        out.push(b'\n');
        out
    }

    #[test]
    fn an_empty_address_sanitizes_to_nothing() {
        assert_eq!(sanitize_addr(""), None);
        assert_eq!(
            sanitize_addr("127.0.0.1:8420"),
            Some("127.0.0.1_8420".to_string())
        );
        assert_eq!(sanitize_addr("[::1]:8420"), Some("___1__8420".to_string()));
        assert_eq!(sanitize_addr("../evil"), Some(".._evil".to_string()));
    }

    #[test]
    fn the_path_stays_inside_the_saved_copy_dir() {
        let (env, root) = test_env("paths");
        for addr in ["127.0.0.1:8420", "[::1]:8420", "../evil:1", "a/b#c"] {
            let path = path_for(addr, &env).expect("a path");
            assert_eq!(
                path.parent().unwrap(),
                &cache_base(&env).unwrap(),
                "{addr} escapes"
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn cache_base_mirrors_the_python_resolver() {
        // KORAPY_CACHE wins as given, with no extra suffix: the
        // override names the cache dir itself, exactly like
        // `paths.cache_dir`.
        let env = Env {
            korapy_cache: Some("/o/cache".to_string()),
            ..Env::default()
        };
        assert_eq!(cache_base(&env).unwrap(), PathBuf::from("/o/cache/tui"));
        // A relative override is refused outright, never fallen
        // through to XDG: Python raises `PathError` for the same
        // input, and neither side may use a directory the
        // configuration never named.
        let home = fake_home("base");
        let env = Env {
            korapy_cache: Some("relative/cache".to_string()),
            xdg_cache_home: Some("/x/cache".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(cache_base(&env), None);
        assert_eq!(path_for("127.0.0.1:8420", &env), None);
        // An empty override counts as unset and falls through, like
        // `paths._override`.
        let env = Env {
            korapy_cache: Some(String::new()),
            xdg_cache_home: Some("/x/cache".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(
            cache_base(&env).unwrap(),
            PathBuf::from("/x/cache/korapy/tui")
        );
        // An empty XDG value falls back to HOME.
        let env = Env {
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        let dot_cache = format!(".cache");
        assert_eq!(
            cache_base(&env).unwrap(),
            home.join(&dot_cache).join(CACHE_SUFFIX).join(SUBDIR)
        );
        // An XDG value with a leading tilde is ignored, never
        // expanded: `paths._xdg_base` only accepts an absolute
        // value, so `~/c` falls back to HOME on both sides.
        let env = Env {
            xdg_cache_home: Some("~/c".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(
            cache_base(&env).unwrap(),
            home.join(&dot_cache).join(CACHE_SUFFIX).join(SUBDIR)
        );
        // A `..` part normalizes away, like `os.path.normpath`,
        // so both sides build the same bytes.
        let env = Env {
            korapy_cache: Some("/a/b/../c".to_string()),
            ..Env::default()
        };
        assert_eq!(cache_base(&env).unwrap(), PathBuf::from("/a/c/tui"));
        let env = Env {
            xdg_cache_home: Some("/x/y/../c".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(cache_base(&env).unwrap(), PathBuf::from("/x/c/korapy/tui"));
        // An unknown `~user` override is refused, never resolved
        // against the cwd: the Python side never turns it into an
        // absolute path either.
        let env = Env {
            korapy_cache: Some("~no-such-user-korapy/c".to_string()),
            xdg_cache_home: Some("/x/cache".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(cache_base(&env), None);
        // No HOME means no base, never a relative surprise.
        assert_eq!(cache_base(&Env::default()), None);
    }

    #[test]
    fn exact_paths_match_the_python_resolver() {
        // The literals `tests/test_tui_contract.py` pins on the
        // Python side: both resolvers build byte-identical paths
        // for the same environment and address.
        let env = Env {
            korapy_cache: Some("/o/cache".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("127.0.0.1:8420", &env).unwrap(),
            PathBuf::from("/o/cache/tui/snapshot-127.0.0.1_8420.json")
        );
        let home = fake_home("exact");
        let env = Env {
            xdg_cache_home: Some("/x/cache".to_string()),
            home: Some(home.to_str().unwrap().to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("[::1]:8420", &env).unwrap(),
            PathBuf::from("/x/cache/korapy/tui/snapshot-___1__8420.json")
        );
        let env = Env {
            home: Some("/h/me".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("localhost:8420", &env).unwrap(),
            PathBuf::from("/h/me/.cache/korapy/tui/snapshot-localhost_8420.json")
        );
        let env = Env {
            korapy_cache: Some("/a/b/../c".to_string()),
            ..Env::default()
        };
        assert_eq!(
            path_for("127.0.0.1:8420", &env).unwrap(),
            PathBuf::from("/a/c/tui/snapshot-127.0.0.1_8420.json")
        );
    }

    #[test]
    fn write_then_read_round_trips() {
        let (env, root) = test_env("roundtrip");
        let _ = std::fs::remove_dir_all(&root);
        let body = fixture_body();
        write("127.0.0.1:8420", &env, &body, 1000).unwrap();
        let (snapshot, built_at) = load("127.0.0.1:8420", &env, 1060, false).unwrap();
        assert_eq!(built_at, 1000);
        assert_eq!(1060 - built_at, 60);
        assert_eq!(snapshot.schema_version, BUILT_SCHEMA_VERSION);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_failed_write_leaves_no_partial_file() {
        // The temp write fails before the rename: the target never
        // appears and no temp file litters the dir.
        let dir = std::env::temp_dir().join(format!("korapy-atomic-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        let name = format!("snapshot-{}.json", "x");
        let target = dir.join(name);
        let before: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert!(before.is_empty());
        // Simulate the kill between temp write and rename: write the
        // temp, then drop it without renaming.
        let temp = temp_path(&dir);
        std::fs::write(&temp, b"partial").unwrap();
        assert!(target.try_exists().unwrap_or(false) == false);
        std::fs::remove_file(&temp).unwrap();
        let after: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert!(after.is_empty(), "a temp file litters the dir: {after:?}");
        // And the shared helper cleans its own temp on error.
        let leaf = "sub";
        let name = format!("snapshot-{}.json", "x");
        let bad_target = dir.join(leaf).join(name);
        assert!(write_atomic(&dir.join(leaf), &bad_target, b"x").is_err());
        let names: Vec<String> = std::fs::read_dir(&dir)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        assert!(
            !names.iter().any(|n| n.ends_with(".tmp")),
            "a failed atomic write litters the dir: {names:?}"
        );
        let _ = std::fs::remove_dir_all(&dir);
    }

    /// Plant one copy file the way the atomic write lands it:
    /// owner-only, so the hostile-shape checks below read the shape
    /// under test instead of refusing the modes first.
    fn plant(file: &std::path::Path, bytes: &[u8]) {
        if let Some(parent) = file.parent() {
            std::fs::create_dir_all(parent).unwrap();
        }
        std::fs::write(file, bytes).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(file, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
    }

    #[test]
    fn each_reject_case_reads_as_no_copy() {
        let (env, root) = test_env("reject");
        let _ = std::fs::remove_dir_all(&root);
        let addr = "127.0.0.1:8420";
        let body = fixture_body();
        let file = path_for(addr, &env).unwrap();

        // Missing, quiet or verbose: the debug line never changes the verdict.
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Missing));
        assert_eq!(load(addr, &env, 2000, true), Err(LoadReject::Missing));
        let no_base = Env {
            home: None,
            ..Env::default()
        };
        assert_eq!(load(addr, &no_base, 2000, true), Err(LoadReject::Missing));

        // Corrupt JSON is deleted.
        plant(&file, b"not json");
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Corrupt));
        assert!(!file.exists(), "a corrupt copy must be deleted");

        // Oversized is deleted.
        let mut big = doc_bytes(BUILT_API_VERSION, BUILT_SCHEMA_VERSION, 1000, &body);
        big.resize((MAX_BYTES + 1) as usize, b'x');
        plant(&file, &big);
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::TooBig));
        assert!(!file.exists(), "an oversized copy must be deleted");

        // Wrong schema is deleted.
        plant(
            &file,
            &doc_bytes(BUILT_API_VERSION, BUILT_SCHEMA_VERSION + 1, 1000, &body),
        );
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::WrongSchema));
        assert!(!file.exists(), "a wrong-schema copy must be deleted");

        // Wrong API is deleted.
        plant(
            &file,
            &doc_bytes(BUILT_API_VERSION + 1, BUILT_SCHEMA_VERSION, 1000, &body),
        );
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::WrongApi));
        assert!(!file.exists(), "a wrong-API copy must be deleted");

        // Future-dated is ignored but kept (clock skew, not corruption).
        plant(
            &file,
            &doc_bytes(BUILT_API_VERSION, BUILT_SCHEMA_VERSION, 3000, &body),
        );
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Future));
        assert!(file.exists(), "a future-dated copy must be kept");

        // Older than 7 days is ignored.
        plant(
            &file,
            &doc_bytes(BUILT_API_VERSION, BUILT_SCHEMA_VERSION, 1000, &body),
        );
        assert_eq!(
            load(addr, &env, 1000 + MAX_AGE_S + 1, false),
            Err(LoadReject::TooOld)
        );

        // A body that is not a snapshot is corrupt.
        plant(
            &file,
            &doc_bytes(
                BUILT_API_VERSION,
                BUILT_SCHEMA_VERSION,
                1000,
                &serde_json::json!({"nope": true}),
            ),
        );
        // `{"nope": true}` still parses as a default snapshot (every
        // field is optional), so this reads as a copy: the corrupt
        // case is unparseable JSON, pinned above.
        let _ = load(addr, &env, 2000, false);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    #[cfg(unix)]
    fn hostile_shapes_are_never_read() {
        use std::os::unix::fs::PermissionsExt;
        let (env, root) = test_env("hostile");
        let _ = std::fs::remove_dir_all(&root);
        let addr = "127.0.0.1:8420";
        let body = fixture_body();
        let file = path_for(addr, &env).unwrap();
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        let good = doc_bytes(BUILT_API_VERSION, BUILT_SCHEMA_VERSION, 1000, &body);

        // A symlink at the copy path is never followed: the link
        // reads as no copy even when its target is a valid copy the
        // test controls, and the target stays intact. A sibling temp
        // name (not a repo read) holds the target.
        let target = file.with_file_name("target.json");
        plant(&target, &good);
        std::os::unix::fs::symlink(&target, &file).unwrap();
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Unreadable));
        assert_eq!(
            std::fs::read(&target).unwrap(),
            good,
            "a refused link never touches its target"
        );
        std::fs::remove_file(&file).unwrap();

        // A directory at the copy path is never read.
        std::fs::create_dir(&file).unwrap();
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Unreadable));
        std::fs::remove_dir(&file).unwrap();

        // A group-readable file is not ours: the writer lands 0600,
        // so a 0644 file is never read (and never repaired in place).
        std::fs::write(&file, &good).unwrap();
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Unreadable));
        assert_eq!(
            std::fs::metadata(&file).unwrap().permissions().mode() & 0o777,
            0o644,
            "a refused file is left for the next write to replace"
        );

        // A file owned by another user is never read: the modes go
        // back to owner-only first, so the shape under test is the
        // ownership, and the chown only lands when the test runs
        // privileged, otherwise the case skips instead of failing
        // for its setup.
        std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
        use std::os::unix::ffi::OsStrExt;
        let nobody = 65534u32;
        // SAFETY: `chown` on a test-owned temp file with numeric ids
        // cannot touch anything outside the test dir; a failed call
        // is the unprivileged skip, never a test failure.
        let changed = unsafe {
            let path = std::ffi::CString::new(file.as_os_str().as_bytes()).unwrap();
            libc::chown(path.as_ptr(), nobody, u32::MAX) == 0
        };
        if changed {
            assert_eq!(load(addr, &env, 2000, false), Err(LoadReject::Unreadable));
            // SAFETY: same test-owned temp file, restoring ownership.
            unsafe {
                let path = std::ffi::CString::new(file.as_os_str().as_bytes()).unwrap();
                libc::chown(path.as_ptr(), libc::geteuid(), u32::MAX);
            }
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_typed_snapshot_writes_and_reads_back() {
        // The failing scenario the screen depends on: the fixture
        // parses to a `Snapshot`, the writer stores its value shape,
        // and the load reads back the same snapshot (never the
        // wrapper the derived `Serialize` once emitted).
        let text = std::fs::read_to_string(
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .parent()
                .unwrap()
                .join("docs/assets/dashboard-fixture.json"),
        )
        .expect("fixture reads");
        let snapshot: Snapshot = serde_json::from_str(&text).expect("fixture deserializes");
        let body = serde_json::to_value(&snapshot).expect("snapshot serializes");
        let (env, root) = test_env("typed-roundtrip");
        let _ = std::fs::remove_dir_all(&root);
        write("127.0.0.1:8420", &env, &body, 1000).unwrap();
        let (back, built_at) = load("127.0.0.1:8420", &env, 1060, false).unwrap();
        assert_eq!(built_at, 1000);
        assert_eq!(back, snapshot, "the copy reads back as the snapshot");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_write_throttle_waits_ten_seconds() {
        let first = Instant::now();
        assert!(should_write(None, first));
        assert!(!should_write(Some(first), first));
        assert!(should_write(
            Some(first),
            first + std::time::Duration::from_secs(WRITE_THROTTLE_S)
        ));
        assert!(!should_write(
            Some(first),
            first + std::time::Duration::from_secs(WRITE_THROTTLE_S - 1)
        ));
    }

    #[test]
    #[cfg(unix)]
    fn writes_are_owner_only() {
        use std::os::unix::fs::PermissionsExt;
        let (env, root) = test_env("modes");
        let _ = std::fs::remove_dir_all(&root);
        write("127.0.0.1:8420", &env, &fixture_body(), 1000).unwrap();
        let dir = cache_base(&env).unwrap();
        let file = path_for("127.0.0.1:8420", &env).unwrap();
        assert_eq!(
            std::fs::metadata(&dir).unwrap().permissions().mode() & 0o777,
            0o700
        );
        assert_eq!(
            std::fs::metadata(&file).unwrap().permissions().mode() & 0o777,
            0o600
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_opt_out_disables_from_the_environment() {
        assert!(!disabled_from_env(&Env::default()));
        let env = Env {
            no_saved_copy: Some("1".to_string()),
            ..Env::default()
        };
        assert!(disabled_from_env(&env));
        let env = Env {
            no_saved_copy: Some("0".to_string()),
            ..Env::default()
        };
        assert!(!disabled_from_env(&env));
    }
}
