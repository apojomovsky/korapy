"""The directories korapy keeps on a host, one resolver each.

Every reader of a korapy directory goes through the function here, so a
path is decided in exactly one place (AGENTS.md, "One fact, one place").
Defaults follow the XDG base directory spec. An override names an
absolute path; a relative one is refused rather than resolved against
whatever the cwd happens to be. An empty override counts as unset.
Every result is normalized, so containment checks against it agree with
paths built by joining onto it.
"""

import os
import re
import stat
from typing import NamedTuple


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


class Session(NamedTuple):
    """One leaf session of a ticket: its directory, role and generation.

    A legacy single-directory session reads as generation 0, its role
    from the role record or worker.
    """

    path: str
    role: str
    gen: int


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


REPO_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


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


#: One role generation below a ticket root: `<role>-<gen>`.
_ROLE_SESSION_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*-[0-9]+")

#: One ticket root directly under the sessions dir: `<repo>-<number>`.
_TICKET_DIR_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*-[1-9][0-9]*")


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


def leaf_ticket(path):
    """`(repo, number)` the session leaf at `path` belongs to, else None.

    A `<ticket>/<role>-<gen>` leaf belongs to its parent ticket; a
    legacy leaf is its own ticket root. Hygiene re-verifies the proof
    against this ticket just before deleting. The parent parse wins only
    when the base cannot name a ticket dir itself, or names a known role
    (a genuine leaf): otherwise a sessions root whose own basename parses
    as `<repo>-<m>` would steal a legacy candidate for the parent's
    ticket.
    """
    from korapy import prompts  # Lazy: settings imports paths at load time.

    base = os.path.basename(path)
    parent = os.path.basename(os.path.dirname(path))
    if _ROLE_SESSION_RE.fullmatch(base):
        parent_ticket = parse_ticket_dirname(parent)
        if parent_ticket is not None and (
            parse_ticket_dirname(base) is None or base.rpartition("-")[0] in prompts.ROLES
        ):
            return parent_ticket
    return parse_ticket_dirname(base)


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


def _legacy_session(ticket):
    """Whether the ticket root itself holds a legacy session.

    Any direct child file proves it: every launch writes `prompt.md`
    there, and hygiene seeds `activity.jsonl`. An empty root reads as
    an empty legacy session: there is nothing to lose, so the usual
    proof still reclaims it. A root holding only role leaves and the
    reviews dir is not one.
    """
    try:
        names = os.listdir(ticket)
    except OSError:
        return False
    if not names:
        return True
    return any(os.path.isfile(os.path.join(ticket, name)) for name in names)


def _legacy_role(ticket, *, on_error="strict"):
    """The role a legacy ticket root was launched with.

    Missing reads as worker, the worker behaviour. `on_error` decides
    what a damaged record does: "strict" raises a usage error (resume
    and tail fail closed: resuming a reviewer with write access, or a
    worker read-only, must be impossible), "lenient" keeps the record
    as-is, worker when it is missing or empty (stop and listings union
    over every leaf they can prove; a damaged record must not hide a
    session's units). Anything else is a programmer error.
    """
    from korapy import prompts  # Lazy: settings imports paths at load time.

    if on_error not in ("strict", "lenient"):
        raise ValueError(f"on_error must be 'strict' or 'lenient', not {on_error!r}")
    try:
        with open(os.path.join(ticket, "role"), encoding="utf-8") as handle:
            role = handle.read().strip()
    except FileNotFoundError:
        return prompts.DEFAULT_ROLE
    except OSError as err:
        if on_error == "lenient":
            return prompts.DEFAULT_ROLE
        raise PathError(f"cannot read the agent's role: {err}") from None
    if role not in prompts.ROLES:
        if on_error == "lenient":
            return role or prompts.DEFAULT_ROLE
        raise PathError(f"unknown role {role!r}: expected one of {', '.join(prompts.ROLES)}")
    return role


def _role_leaves(ticket):
    """`[Session]` for each generation dir holding a session, oldest first."""
    try:
        names = sorted(os.listdir(ticket))
    except OSError:
        return []
    found = []
    for name in names:
        if not _ROLE_SESSION_RE.fullmatch(name):
            continue
        role, _, gen = name.rpartition("-")
        path = os.path.join(ticket, name)
        if not os.path.isdir(path):
            continue
        if not os.path.isfile(os.path.join(path, "prompt.md")):
            continue
        found.append(Session(path, role, int(gen)))
    found.sort(key=lambda s: (s.gen, s.role))
    return found


def ticket_sessions(repo, number, env=None, root=None):
    """Every leaf session of one ticket, legacy first, then oldest first.

    The legacy single-directory session, when present, reads as
    generation 0 with its recorded role. One listing, one place: resume
    picks the newest of a role from it, stop and close-previous union
    over it, hygiene enumerates it.
    """
    ticket = ticket_session_dir(repo, number, env=env, root=root)
    found = []
    if _legacy_session(ticket):
        found.append(Session(ticket, _legacy_role(ticket, on_error="lenient"), 0))
    return found + _role_leaves(ticket)


def newest_session(repo, number, role=None, env=None, root=None):
    """The newest session dir of one ticket and role, or None.

    A filter over `ticket_sessions`: `role` None reads as worker, the
    worker behaviour. A role generation dir wins over the legacy dir;
    the highest generation wins. The legacy dir matches only its
    recorded role, checked strictly, but only when the legacy dir is
    the selected leaf: an unreadable or unknown role record next to a
    healthy role leaf does not block that leaf. On the legacy dir the
    record is a usage error.
    """
    from korapy import prompts  # Lazy: settings imports paths at load time.

    want = str(role or "") or prompts.DEFAULT_ROLE
    ticket = ticket_session_dir(repo, number, env=env, root=root)
    best = None
    legacy = False
    for session in ticket_sessions(repo, number, env=env, root=root):
        if session.path == ticket:
            legacy = True
            continue
        if session.role == want and (best is None or session.gen > best.gen):
            best = session
    if best is not None:
        return best.path
    if not legacy:
        return None
    if _legacy_role(ticket, on_error="strict") != want:
        return None
    return ticket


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
        with os.fdopen(fd, "w") as f:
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
