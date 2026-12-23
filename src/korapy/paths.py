"""The directories korapy keeps on a host, one resolver each.

Every reader of a korapy directory goes through the function here, so a
path is decided in exactly one place (AGENTS.md, "One fact, one place").
Defaults follow the XDG base directory spec. An override names an
absolute path; a relative one is refused rather than resolved against
whatever the cwd happens to be. An empty override counts as unset.
Every result is normalized, so containment checks against it agree with
paths built by joining onto it.

Role-aware session leaves resolve through `korapy.prompts`, which owns
the role vocabulary: this module stays the bottom layer and imports no
korapy module.
"""

import os
import re
import stat


#: Owner-only directory mode for state and config dirs. Host
#: writers converted to `ensure_dir` pass this, so a permissive
#: umask never leaves those trees group-writable behind them.
DIR_MODE = 0o700

#: Owner-only file mode for state, tokens and the board store.
#: `atomic_write_text` already inherits 0600 from `mkstemp`; every
#: explicit `os.open` and `os.chmod` for host files names this.
FILE_MODE = 0o600

#: The `gh` shim stays executable for the owner; group and world may
#: read and execute but never write. Safe only inside a `DIR_MODE` dir,
#: which the doctor row verifies.
SHIM_MODE = 0o755


class PathError(ValueError):
    """A directory override is unusable (exit 4, configuration error)."""


def _override(var, env):
    """The normalized absolute path in `var`, None when unset or empty."""
    value = env.get(var)
    if not value:
        return None
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise PathError(f"{var}={value!r} must be an absolute path")
    return os.path.normpath(path)


def _xdg_base(xdg_var, xdg_default, env):
    """The XDG base dir: the absolute `xdg_var` value, else the default.

    A relative value is invalid and ignored, per the XDG spec. The
    default carries `~` and is expanded. Normalized, without any
    application suffix. Every XDG-based dir resolves its base here, so
    the fallback agrees in one place.
    """
    base = env.get(xdg_var)
    if not base or not os.path.isabs(base):
        # The XDG spec says a relative value is invalid and must be ignored.
        base = os.path.expanduser(xdg_default)
    return os.path.normpath(base)


def _resolve(override_var, xdg_var, xdg_default, env):
    env = os.environ if env is None else env
    override = _override(override_var, env)
    if override:
        return override
    return os.path.normpath(os.path.join(_xdg_base(xdg_var, xdg_default, env), "korapy"))


def config_home(env=None):
    """The XDG config home: `XDG_CONFIG_HOME`, else `~/.config`.

    The base for the systemd user unit dir. Unlike `config_dir`, it
    never applies the `KORAPY_CONFIG` override and carries no `korapy`
    suffix.
    """
    env = os.environ if env is None else env
    return _xdg_base("XDG_CONFIG_HOME", "~/.config", env)


def state_dir(env=None):
    """Ledgers, the board store and logs: `KORAPY_STATE`, else XDG state."""
    return _resolve("KORAPY_STATE", "XDG_STATE_HOME", "~/.local/state", env)


def config_dir(env=None):
    """Host config, project registrations, the API token: `KORAPY_CONFIG`."""
    return _resolve("KORAPY_CONFIG", "XDG_CONFIG_HOME", "~/.config", env)


def cache_dir(env=None):
    """Scratch files, such as PR body drafts: `KORAPY_CACHE`, else XDG cache."""
    return _resolve("KORAPY_CACHE", "XDG_CACHE_HOME", "~/.cache", env)


def github_cache_dir(env=None):
    """The host-shared GitHub read cache: `<cache>/github`, resolved here only.

    The one resolver for the read cache root (docs/19, section 3): every
    cache key builds under it, so no second copy of the location exists.
    """
    env = os.environ if env is None else env
    return os.path.join(cache_dir(env), "github")


#: The TUI saved-copy directory name under the cache dir: one saved
#: snapshot per server address lives here (ticket 1522), so the cache
#: dir stays the one fact and this suffix never repeats elsewhere.
TUI_SAVED_COPY_DIRNAME = "tui"

#: The saved-copy file shape: `snapshot-<addr>.json` where `<addr>` is
#: the sanitized server address. The prefix keeps saved copies apart
#: from ticket scratch (`<repo>/scratch/<n>`) under the same cache.
TUI_SAVED_COPY_PREFIX = "snapshot-"

#: Characters that survive unsanitized in a saved-copy file name: the
#: rest become `_`, so no address (`:` brackets, `/`, `..`) can leave
#: the saved-copy dir.
_TUI_ADDR_KEEP = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")


def tui_saved_copy_dir(env=None):
    """The TUI saved-copy dir: `<cache>/tui`, resolved here only.

    The one resolver for the saved-copy root (ticket 1522): every
    saved-copy path builds under it, so no second copy of the location
    exists. Like every cache path, the base follows `cache_dir`.
    """
    env = os.environ if env is None else env
    return os.path.join(cache_dir(env), TUI_SAVED_COPY_DIRNAME)


def sanitize_tui_addr(addr):
    """The file-safe form of a `--addr` value: kept chars stay, rest is `_`.

    The one sanitizer for saved-copy file names. An empty address is a
    usage error: a saved copy without an address would collide across
    servers instead of staying one file per server.
    """
    text = str(addr or "")
    if not text:
        raise PathError("tui saved-copy address must not be empty")
    return "".join(c if c in _TUI_ADDR_KEEP else "_" for c in text)


def tui_saved_copy_path(addr, env=None):
    """The saved-copy file for one server address, resolved here only.

    One file per `--addr`: the sanitized address joins the saved-copy
    dir, so readers never build the path themselves. The result stays
    inside the dir by construction (the sanitizer leaves no separator).
    """
    env = os.environ if env is None else env
    return os.path.join(
        tui_saved_copy_dir(env), f"{TUI_SAVED_COPY_PREFIX}{sanitize_tui_addr(addr)}.json"
    )


def sessions_dir(env=None):
    """One directory per agent session: `KORAPY_SESSIONS`, else `<state>/sessions`."""
    env = os.environ if env is None else env
    return _override("KORAPY_SESSIONS", env) or os.path.join(state_dir(env), "sessions")


def host_ledger_path(env=None):
    """The host-wide resource ledger file, shared by every project on this host.

    The one deliberate exception to the override rule: a shared ledger
    must not move under a running fleet, so `KORAPY_STATE` is ignored
    here and the XDG state base decides alone. Callers never read the
    environment straight; they go through this helper.
    """
    env = os.environ if env is None else env
    return os.path.normpath(
        os.path.join(
            _xdg_base("XDG_STATE_HOME", "~/.local/state", env), "korapy", "host-resources.json"
        )
    )


def hub_state_dir(env=None):
    """The hub's own state dir: `KORAPY_HUB_STATE`, else `<state>/hub`.

    The hub database lives under its own dir so it never shares files
    with a worker host's ledgers, even on the same machine.
    """
    env = os.environ if env is None else env
    override = _override("KORAPY_HUB_STATE", env)
    if override:
        return override
    return os.path.join(state_dir(env), "hub")


def hub_db_path(env=None):
    """The hub database: `<hub-state>/hub.sqlite`, resolved here only."""
    env = os.environ if env is None else env
    return os.path.join(hub_state_dir(env), "hub.sqlite")


def hub_token_path(env=None):
    """This host's hub token: `<config>/hub-token`, resolved here only.

    The file holds the token minted for this host.
    It is never the dashboard API token file.
    """
    return os.path.join(config_dir(env), "hub-token")


def api_token_path(env=None):
    """The dashboard API token: `<config>/token`, resolved here only.

    The file holds the Bearer [REDACTED] `korapy serve --new-token` mints and
    a non-loopback `korapy serve` bind requires. Read at call time, never
    a setting.
    """
    return os.path.join(config_dir(env), "token")


def github_budget_path(env=None):
    """The last recorded GitHub request budget: `<state>/github-budget.json`.

    The one resolver for the budget cache file: the `gh` seam records
    its rate-limit readings here, and the snapshot reads them back.
    Only budget numbers, never tokens, logins or headers.
    """
    env = os.environ if env is None else env
    return os.path.join(state_dir(env), "github-budget.json")


#: The shared name grammar: a leading letter, digit or underscore,
#: then letters, digits, `_`, `.` or `-`. The one exported pattern
#: every repo, unit and session-dir name shares: readers build their
#: own full patterns from `REPO_NAME.pattern`, never a second literal.
REPO_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def fold_repo(repo: str) -> str:
    """`owner/name` folded for a key or a comparison, never for a call.

    Lookups ignore case, so case variants name one repository: the
    merge lock and the read cache key on this.
    """
    return repo.lower()


def plain_repo_name(repo):
    """True for a plain repository name: one path part, not a `.git` name.

    The one rule every repo-named path or unit name shares.
    """
    return isinstance(repo, str) and bool(REPO_NAME.fullmatch(repo)) and not repo.endswith(".git")


def ticket_session_dir(repo, number, env=None, root=None):
    """One ticket's session root, `<sessions>/<repo>-<number>`.

    Each role generation lives in its own leaf below it
    (`role_session_dir`); a legacy single-directory session keeps its
    files directly here and reads as generation 0. Review records live
    here too, beside the leaves. `root` replaces the sessions dir
    (tests, a reviewer outside the host's session tree). A repo name
    that could leave the root, or a number that is not a positive
    integer, is a usage error.
    """
    repo = str(repo or "")
    if not plain_repo_name(repo):
        raise PathError(f"repo name {repo!r} is not a plain repository name")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise PathError(f"ticket number {number!r} must be a positive integer")
    return os.path.join(root or sessions_dir(env), f"{repo}-{number}")


def ticket_scratch_dir(repo, number, env=None, root=None):
    """One ticket's scratch directory, `<cache>/<repo>/scratch/<number>`.

    Agent runs write probe and coverage scratch here, so the files stay
    under one ticket-keyed root a `worktree`-selector hygiene rule
    reclaims by template (a bare number parses as the ticket through
    the leading-number rule). `root` replaces the cache dir (tests).
    A repo name that could leave the root, or a number that is not a
    positive integer, is a usage error.
    """
    repo = str(repo or "")
    if not plain_repo_name(repo):
        raise PathError(f"repo name {repo!r} is not a plain repository name")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise PathError(f"ticket number {number!r} must be a positive integer")
    return os.path.join(project_cache_dir(repo, env=env, root=root), "scratch", str(number))


def project_cache_dir(repo, env=None, root=None):
    """One repo's cache root, `<cache>/<repo>`.

    The one resolver for the per-project cache root: ticket scratch
    (`ticket_scratch_dir`) and per-worktree build caches resolve under
    it, so no second copy of the location exists. `root` replaces the
    cache dir (tests). A repo name that could leave the root is a
    usage error.
    """
    repo = str(repo or "")
    if not plain_repo_name(repo):
        raise PathError(f"repo name {repo!r} is not a plain repository name")
    return os.path.join(root or cache_dir(env), repo)


#: The per-worktree build-cache directory name under the repo's cache
#: root: `builds`, beside `scratch`, so one listing tells ticket
#: scratch from build caches.
BUILD_CACHE_DIRNAME = "builds"

#: The per-worktree build-cache entry shape: `build-<n>-<slug>` where
#: `<n>-<slug>` is the worktree basename, the same token the
#: `worktree` hygiene selector renders. The one shape `korapy gc`
#: plans; readers never build the name themselves.
BUILD_CACHE_PREFIX = "build-"


def worktree_build_cache_root(repo, env=None, root=None):
    """The per-worktree build-cache root, `<cache>/<repo>/builds`.

    The one resolver for it: every build-cache path builds under it,
    so no second copy of the location exists. Like every cache path,
    the base follows `cache_dir`.
    """
    return os.path.join(project_cache_dir(repo, env=env, root=root), BUILD_CACHE_DIRNAME)


#: A worktree token: `<n>-<slug>`, the basename `ensure_worktree`
#: renders for ticket `n` (digits without a leading zero, then a slug
#: of letters, digits, `_`, `.` or `-`).
_WORKTREE_TOKEN_RE = re.compile(r"[1-9][0-9]*-[A-Za-z0-9_.-]+")
_LEADING_NUMBER_RE = re.compile(r"([1-9][0-9]*)-")


def parse_worktree_token(token):
    """The ticket number a worktree token names, else None.

    The one parser for the `<n>-<slug>` basename shape: a token with
    no leading ticket number cannot name its ticket's entry, so it is
    never a build-cache candidate.
    """
    if not isinstance(token, str):
        return None
    if not _WORKTREE_TOKEN_RE.fullmatch(token):
        return None
    match = _LEADING_NUMBER_RE.match(token)
    if match is None:
        return None
    return int(match.group(1))


def worktree_build_cache_path(repo, token, env=None, root=None):
    """One worktree's build-cache dir, `<root>/build-<token>`.

    The one builder for the entry name: the token renders exactly one
    way, so the plan and the remover agree. A repo name or token that
    could leave the root is a usage error.
    """
    repo = str(repo or "")
    if not plain_repo_name(repo):
        raise PathError(f"repo name {repo!r} is not a plain repository name")
    token = str(token or "")
    if parse_worktree_token(token) is None:
        raise PathError(f"worktree token {token!r} is not <n>-<slug>")
    return os.path.join(
        worktree_build_cache_root(repo, env=env, root=root), f"{BUILD_CACHE_PREFIX}{token}"
    )


#: One ticket root directly under the sessions dir: `<repo>-<number>`.
_TICKET_DIR_RE = re.compile(rf"{REPO_NAME.pattern}-[1-9][0-9]*")


def parse_ticket_dirname(name):
    """`(repo, number)` for a ticket root dirname, else None.

    The repo is the longest leading part that leaves a trailing
    `-<number>`, the same split as unit names, so a repo with hyphens
    still splits one way.
    """
    if not isinstance(name, str):
        return None
    if not _TICKET_DIR_RE.fullmatch(name):
        return None
    repo, _, number = name.rpartition("-")
    if not plain_repo_name(repo):
        return None
    return repo, int(number)


def role_session_dir(repo, number, role, gen, env=None, root=None):
    """One role generation's session dir, `<ticket>/<role>-<gen>`.

    A launch writes here instead of the ticket root, so a reviewer
    launch never overwrites the worker's record. A bad role or a
    generation that is not an integer of 0 or more is a usage error.
    """
    role = str(role or "")
    if not plain_repo_name(role):
        raise PathError(f"role name {role!r} is not a plain role name")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
        raise PathError(f"session generation {gen!r} must be an integer of 0 or more")
    return os.path.join(ticket_session_dir(repo, number, env=env, root=root), f"{role}-{gen}")


def ensure_dir(path, mode=DIR_MODE):
    """Create `path` and missing parents with `mode`, like `mkdir -p`.

    The one owner for host writers' directory modes (state and config
    dirs, the board and hub stores, locks, tokens, the `gh` shim dir):
    a permissive umask never leaves those trees group-writable, even
    when the caller names a nested dir and the top-level state dir does
    not exist yet. Every level created here carries `mode`; an existing
    directory is left as-is (never tightened here): the doctor row
    reports an insecure mode instead of silently changing it.
    """
    target = os.path.normpath(path)
    missing = []
    cursor = target
    while cursor and not os.path.isdir(cursor):
        missing.append(cursor)
        parent = os.path.dirname(cursor)
        if parent == cursor:
            break
        cursor = parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode)
        except FileExistsError:
            pass
    if not os.path.isdir(target):
        raise FileExistsError(f"{target} exists and is not a directory")
    return path


def is_group_or_world_writable(path):
    """True when `path` carries a group or world write bit.

    Fail closed: a stat failure (a race, a vanished file) reads as
    writable, so the doctor row fails instead of passing blind.
    """
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return True
    return bool(mode & 0o022)


def open_fd(fd, mode, encoding=None):
    """A file object owning the raw descriptor `fd`. The one `os.fdopen` caller.

    `os.fdopen` leaves `fd` open when it fails early: a bad mode, a
    directory, or a binary mode with an encoding. This closes it before
    the error goes on. When it fails late, after the raw file took
    ownership (an unknown encoding, `w+` on a pipe), Python has already
    closed `fd`: the second close here then fails with EBADF, which is
    ignored, or closes another file that reused the number.

    So callers keep to arguments that cannot fail late: `fd` is a
    regular file, `mode` is the literal `w` or `wb`, and `encoding` is
    `utf-8` or omitted (always omitted with `wb`). The caller's own
    cleanup (its temp file) stays with the caller.
    """
    try:
        return os.fdopen(fd, mode, encoding=encoding)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def sqlite_read_only_uri(path):
    """The `sqlite3.connect(..., uri=True)` URI opening `path` read-only.

    The one spelling of that URI: the path is percent-encoded, so a `?`,
    `#` or `%` in it stays part of the file name. An absolute path gets
    an empty authority, so a doubled leading slash never reads as one.
    """
    from urllib.parse import quote

    raw = os.fsencode(path)
    prefix = "file://" if raw.startswith(b"/") else "file:"
    return f"{prefix}{quote(raw)}?mode=ro"


def atomic_write_text(target, text):
    """Write `text` to `target` atomically: temp file plus rename.

    A crash or SIGKILL mid-write would otherwise leave a truncated state
    file; `os.replace` makes each save all-or-nothing. The temp file lives
    in the target directory so the rename never crosses filesystems, and
    it is removed when the write fails. Raises OSError; the caller creates
    the parent directory first.
    """
    import tempfile

    directory = os.path.dirname(target) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state.", suffix=".tmp")
    try:
        with open_fd(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
