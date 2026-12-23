"""The host-shared GitHub read cache with a time-to-live (docs/19, section 3).

Three reads are cached, each under its own time-to-live: PR state
(``Forge.pull_request``), issue labels (``Tracker.item`` label names),
and the rate-limit reading. A fourth entry memoizes the login the keys
are scoped under (``SELF_TTL_S``). The merge gate and every deciding
path keep reading live: the cache serves polling scripts and queue
scans, never a merge precondition, a claim, or a takeoff row.

An entry is one JSON file, ``{"fetched_at": <epoch>, "ttl_s": <n>,
"payload": {...}}``. An unreadable or corrupt entry reads as a miss,
and a write never fails the caller: the cache fails open, the verbs
fail closed. Key building spends no GitHub call (the login comes from
the in-process memo or the self file, the repo is the caller's
spelling), so a hit costs zero and a miss costs what the adapter costs
today; a rename leaves the old entry to expire within one TTL.

Keys keep tenants apart. The file path is
``<github_cache>/<login>/<owner>/<repo>/<verb>-<args>.json``, where
``login`` is the forge's ``current_user`` (so two accounts on one host
never share entries) and ``owner/repo`` is the tracker's canonical
spelling as the caller passes it, case folded (so two repositories
never share entries, and case variants of one always do). The login memo lives at
``<github_cache>/self-<tokenhash>/self.json``, where ``tokenhash`` is
the hex SHA-256 of the token: hash only, so two accounts never share
it and no token material ever enters a key or a file.
"""

import hashlib
import json
import os
import re
import time

from korapy import paths

#: Seconds a cached PR state stays fresh: ships poll it while waiting
#: for checks, far more often than the state changes.
PR_STATE_TTL_S = 60

#: Seconds cached issue labels stay fresh: coordinators scan queues far
#: more often than labels change.
ISSUE_LABELS_TTL_S = 300

#: Seconds a cached rate-limit reading stays fresh: the verb reports it,
#: while the retry path's own read stays live (a reset decision on a
#: stale reading would wait wrong).
RATE_LIMIT_TTL_S = 60

#: Seconds a memoized login stays fresh: the common case then costs no
#: call, and two accounts still never share an entry.
SELF_TTL_S = 300

#: Cache-key parts share the name grammar: same alphabet as
#: `paths.REPO_NAME`, aliased so the two can never drift. Anything
#: outside it hashes instead of escaping, so a future tightening only
#: misses the cache (the caller reads live) and a loosening only
#: names a file the old code would have hashed.
_SAFE_PART = paths.REPO_NAME
_HEX = re.compile(r"[0-9a-f]+")


def token_hash(token: str) -> str:
    """Hex SHA-256 of ``token``: the tenant key that is never the secret."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def production_token_hash(*, source=None) -> str:
    """Hex SHA-256 of the ``gh`` token, or "" when it cannot be read.

    The token comes from the transport's one token source (the same
    seam the stdlib transport reads it through), so this module never
    touches the ``gh`` seam and knows no provider URL or shape: the
    token is hashed at once and never stored, logged, or placed in
    an argument list. Without a readable token the login memo stays
    per-process only, and every other entry still keys on the live
    login: correctness never depends on this succeeding.
    """
    if source is None:
        from korapy.github import transport

        source = transport.gh_auth_token_source()
    try:
        token = (source() or "").strip()
    except Exception:
        return ""
    if not token:
        return ""
    return token_hash(token)


def _safe(text) -> str:
    """``text`` as one safe path part, or a ``h-<digest>`` fallback.

    Anything outside the safe alphabet (a slash, a leading dot, an
    empty value) hashes instead of escaping: tenants still never share
    a file, and no key ever leaves its root.
    """
    if isinstance(text, str) and _SAFE_PART.fullmatch(text):
        return text
    raw = text.encode("utf-8") if isinstance(text, str) else repr(text).encode("utf-8")
    return "h-" + hashlib.sha256(raw).hexdigest()[:32]


def _repo_parts(repo):
    """``(owner, name)`` as safe, case-folded path parts, else None.

    A repo spelling without exactly one slash separating two non-empty
    names has no key: the caller then reads live instead of guessing.
    """
    parts = paths.fold_repo(repo).split("/") if isinstance(repo, str) else []
    if len(parts) != 2 or not all(parts):
        return None
    return _safe(parts[0]), _safe(parts[1])


def _repo_dir(root, login, repo):
    """``<root>/<login>/<owner>/<repo>`` for a key, else None (read live)."""
    if not isinstance(login, str) or not login:
        return None
    parts = _repo_parts(repo)
    if parts is None:
        return None
    return os.path.normpath(os.path.join(root, _safe(login), *parts))


def _numbered(root, login, repo, number, stem):
    """``<repo dir>/<stem>-<number>.json`` for a key, else None (read live)."""
    directory = _repo_dir(root, login, repo)
    if directory is None:
        return None
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return None
    return os.path.join(directory, f"{stem}-{number}.json")


def pr_path(root, login, repo, number):
    """The key for one PR state entry, else None (read live)."""
    return _numbered(root, login, repo, number, "pr")


def labels_path(root, login, repo, number):
    """The key for one item's labels entry, else None (read live)."""
    return _numbered(root, login, repo, number, "labels")


def rate_limit_path(root, login):
    """The key for one account's rate-limit entry, else None (read live)."""
    if not isinstance(login, str) or not login:
        return None
    return os.path.join(root, _safe(login), "rate_limit.json")


def self_path(root, token_hash_value):
    """The key for one token's login memo, else None (memo disabled).

    The full pattern is ``<github_cache>/self-<tokenhash>/self.json``:
    the directory carries the hash so two accounts never share the
    file, and the file itself holds the login name, never the secret.
    """
    if not isinstance(token_hash_value, str) or not token_hash_value:
        return None
    if _HEX.fullmatch(token_hash_value) is None:
        return None
    return os.path.join(root, f"self-{token_hash_value}", "self.json")


def _rate_limit_ok(payload) -> bool:
    """Whether ``payload`` is a live-shaped rate-limit reading.

    Anything short of the shape is a miss, never a guess: the caller
    then reads live and overwrites the entry. A resource the provider
    does not name may be absent, but a named one with a mistyped entry
    (a hand edit, bit rot) reads as a miss instead of rendering as
    unknown until TTL expiry.
    """
    if not isinstance(payload, dict):
        return False
    known = ("core", "graphql")
    if not any(name in payload for name in known):
        return False
    for name in known:
        if name not in payload:
            continue
        entry = payload[name]
        if not isinstance(entry, dict):
            return False
        remaining = entry.get("remaining")
        reset = entry.get("reset")
        if remaining is not None and (
            isinstance(remaining, bool) or not isinstance(remaining, int)
        ):
            return False
        if reset is not None and (isinstance(reset, bool) or not isinstance(reset, (int, float))):
            return False
    return True


def _read_entry(path, now):
    """The entry payload at ``path`` when fresh, else None (a miss).

    Missing, unreadable, corrupt, wrong-shaped, or expired entries all
    read as a miss: the caller then reads live. Never raises.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(raw, dict):
        return None
    fetched = raw.get("fetched_at")
    ttl = raw.get("ttl_s")
    payload = raw.get("payload")
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        return None
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl < 0:
        return None
    if not isinstance(payload, dict):
        return None
    if now - float(fetched) > float(ttl):
        return None
    return payload


def _write_entry(path, payload, ttl_s, now):
    """Store ``payload`` at ``path`` with ``ttl_s``. Best-effort, never raises."""
    try:
        parent = os.path.dirname(path)
        if parent:
            paths.ensure_dir(parent)
        paths.atomic_write_text(
            path,
            json.dumps({"fetched_at": now, "ttl_s": ttl_s, "payload": payload}, sort_keys=True),
        )
    except (OSError, ValueError, TypeError):
        return


class ReadCache:
    """The TTL file store over one cache root (a temp dir in tests).

    ``now`` is the clock (tests pass a counter), ``token_hash`` the hex
    token digest scoping the login memo ("" disables the memo file and
    keeps the memo per process). Every method fails open except
    ``cached_login``, which re-raises the provider's own failure so the
    verb reports it instead of guessing.
    """

    def __init__(self, root, *, now=None, token_hash=""):
        self.root = root
        self._now = time.time if now is None else now
        self.token_hash = token_hash or ""
        self._logins = {}

    def cached_login(self, current_user):
        """The forge login, memoized in-process and in the self file.

        The first call in a process with a cold file costs the one
        ``current_user`` call; later calls in this process, and later
        processes within ``SELF_TTL_S``, cost nothing. A provider
        failure raises to the caller (fail closed); a cache fault
        reads as a miss and re-resolves live (fail open).
        """
        key = self.token_hash
        if key in self._logins:
            return self._logins[key]
        path = self_path(self.root, key) if key else None
        if path is not None:
            payload = _read_entry(path, self._now())
            login = payload.get("login") if isinstance(payload, dict) else None
            if isinstance(login, str) and login and "/" not in login:
                self._logins[key] = login
                return login
        login = current_user()
        if not isinstance(login, str) or not login:
            raise ValueError(f"unusable cached login {login!r}")
        if path is not None:
            _write_entry(path, {"login": login}, SELF_TTL_S, self._now())
        self._logins[key] = login
        return login

    def get_pr(self, login, repo, number):
        """The cached PR payload dict, else None (read live)."""
        path = pr_path(self.root, login, repo, number)
        if path is None:
            return None
        return _read_entry(path, self._now())

    def put_pr(self, login, repo, number, payload):
        """Cache one PR payload dict. Best-effort, never raises."""
        path = pr_path(self.root, login, repo, number)
        if path is None or not isinstance(payload, dict):
            return
        _write_entry(path, payload, PR_STATE_TTL_S, self._now())

    def get_labels(self, login, repo, number):
        """The cached label names, else None (read live)."""
        path = labels_path(self.root, login, repo, number)
        if path is None:
            return None
        payload = _read_entry(path, self._now())
        names = payload.get("labels") if isinstance(payload, dict) else None
        if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
            return None
        return list(names)

    def put_labels(self, login, repo, number, names):
        """Cache one item's label names. Best-effort, never raises."""
        path = labels_path(self.root, login, repo, number)
        if path is None:
            return
        if not isinstance(names, (list, tuple)) or any(not isinstance(name, str) for name in names):
            return
        _write_entry(path, {"labels": list(names)}, ISSUE_LABELS_TTL_S, self._now())

    def get_rate_limit(self, login):
        """The cached rate-limit reading, else None (read live).

        A misshaped entry reads as a miss, the way ``get_labels``
        rejects a bad labels payload: the caller then reads live.
        """
        path = rate_limit_path(self.root, login)
        if path is None:
            return None
        payload = _read_entry(path, self._now())
        if not _rate_limit_ok(payload):
            return None
        return payload

    def put_rate_limit(self, login, payload):
        """Cache one rate-limit reading. Best-effort, never raises."""
        path = rate_limit_path(self.root, login)
        if path is None or not isinstance(payload, dict):
            return
        _write_entry(path, payload, RATE_LIMIT_TTL_S, self._now())

    def _drop_repo_files(self, repo, match):
        """Delete the repo dir's files matching ``match`` under every login.

        Login-free on purpose: invalidation costs no call (section 6),
        and deleting another tenant's entry for the same key only
        forces a fresh live read there, never a stale one. A delete
        that finds no file succeeds. Targets are normalized against
        the root and must stay under it, and a symlinked login, owner,
        or repo directory is never descended into, so deletion stays
        inside the declared root. Never raises.
        """
        parts = _repo_parts(repo)
        if parts is None:
            return
        wanted = os.path.normpath(os.path.join(*parts))
        root_norm = os.path.normpath(self.root)
        try:
            logins = os.listdir(self.root)
        except OSError:
            return
        for login in logins:
            if not isinstance(login, str) or login in (".", ".."):
                continue
            target = os.path.normpath(os.path.join(root_norm, login, wanted))
            if target != root_norm and not target.startswith(root_norm + os.sep):
                continue
            login_dir = os.path.join(self.root, login)
            owner_dir = os.path.join(login_dir, parts[0])
            if os.path.islink(login_dir) or os.path.islink(owner_dir) or os.path.islink(target):
                continue
            try:
                names = os.listdir(target)
            except OSError:
                continue
            for name in names:
                if match(name):
                    try:
                        os.remove(os.path.join(target, name))
                    except OSError:
                        pass

    def invalidate_pr(self, repo, number):
        """Drop one PR's state entry under every login. Never raises."""
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            return
        self._drop_repo_files(repo, lambda name: name == f"pr-{number}.json")

    def invalidate_labels(self, repo, number):
        """Drop one item's labels entry under every login. Never raises."""
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            return
        self._drop_repo_files(repo, lambda name: name == f"labels-{number}.json")

    def invalidate_repo_labels(self, repo):
        """Drop one repo's label entries under every login. Never raises."""
        self._drop_repo_files(
            repo, lambda name: name.startswith("labels-") and name.endswith(".json")
        )
