"""A stdlib HTTPS transport for the loop's GitHub read paths.

Every loop pass today spends one ``gh`` subprocess per GitHub read: a
new process and a new TLS connection each time, with no conditional
requests. This module replaces the subprocess behind the existing
``run(args)`` seam with ``http.client`` over one keep-alive
``HTTPSConnection`` per host, shared by the pass, plus conditional
reads: a GET the store holds an ETag and a body for carries
``If-None-Match``, and a 304 serves the stored body (counted as
revalidated, not spent).

The seam contract is unchanged: ``run(args, timeout=None, paced=False)``
takes the same ``gh api`` argv the adapters already build, returns
stdout on success, and raises ``GhError`` on failure, so every
existing fake keeps working and ``paced_run``/``graphql`` (pacing,
the call log, the reset-wait retry) see the same calls as today.
``paced`` is accepted and ignored: pacing happens outside, the way it
does for the subprocess runner.

Only GETs under ``repos/`` and GraphQL POSTs are conditional. Writes
are never conditional (a stale precondition must never gate a write),
and ``rate_limit`` is never conditional either: the retry helper
decides on fresh budget data, never on a served body. A response that
carries no ETag is never revalidated later: the next read is a plain
GET, exactly as without the transport.

ETag keys ignore the ``since`` query parameter. The feed cursor only
moves forward, so a 304 against the stored version proves nothing
changed since the stored fetch, which covers any newer cursor; page
and state parameters stay in the key, since those are different
representations. GraphQL POSTs key on the query hash plus sorted
variables, with ``owner/name`` variables as the repo when present.

Bodies larger than ``MAX_CACHED_BODY`` store the ETag with no body
and are never revalidated: the next read is a plain GET, since a
conditional read would 304 and then refetch, costing two calls where
one suffices. Sizes stay bounded both ways: one row per distinct
non-``since`` URL, overwritten on every fresh read.

The token comes from ``gh auth token`` once per pass's shared
transport (one subprocess per pass, held in memory only, never
written, logged, or placed in an argument list) and rides as an
``Authorization`` header. Tests inject a token string or a token
source, so no test shells out.
"""

import hashlib
import http.client
import json
import os
import urllib.parse

from korapy import cmdtext, settings
from korapy.github import gh

#: The only host the transport dials: GitHub's REST and GraphQL APIs.
API_HOST = "api.github.com"

#: The API version header every request carries.
API_VERSION = "2022-11-28"

#: Responses larger than this store their ETag with no body: a later
#: 304 refetches once instead of serving a large stored copy, so the
#: etag table stays small while correctness never depends on the cap.
MAX_CACHED_BODY = 65536

#: The setting selecting the transport. ``"http"`` is the new stdlib
#: transport; ``"gh"`` falls back to the ``gh`` subprocess runner.
TRANSPORT_SETTING = "github.transport"
_HTTP = "http"
_GH = "gh"


def _check_transport(value):
    if value not in (_HTTP, _GH):
        raise ValueError(f"must be {_HTTP!r} or {_GH!r}, got {value!r}")
    return value


settings.register(
    TRANSPORT_SETTING,
    str,
    _HTTP,
    "GitHub API transport for the loop's read paths: stdlib HTTPS or the gh subprocess",
    check=_check_transport,
)


def transport_name(resolved=None) -> str:
    """The effective transport: the one reader of `github.transport`.

    `resolved` is a settings `Resolved` when the caller already holds
    one. Without one the value is resolved live, falling back to the
    built-in default when the settings file cannot be read, the way
    the retry bound does: the seam must never break a call over a
    settings read.
    """
    if resolved is None:
        try:
            resolved = settings.load(root=settings.find_root(os.getcwd()))
        except settings.SettingsError:
            return _HTTP
    try:
        return _check_transport(resolved[TRANSPORT_SETTING])
    except KeyError:
        return _HTTP


def http_selected(resolved=None) -> bool:
    """Whether the stdlib transport is selected (else the `gh` fallback)."""
    return transport_name(resolved) == _HTTP


class MemoryEtags:
    """The etag mapping in memory: the default, and what tests use.

    Production threads a store-backed mapping with the same two
    methods, so ETags survive across passes; the transport never
    knows which one it holds.
    """

    def __init__(self):
        self._rows = {}

    def get_etag(self, repo, path):
        """``(etag, body, url)`` for ``(repo, path)``, ``(None, None, "")`` when unknown."""
        row = self._rows.get((repo, path))
        if row is None:
            return None, None, ""
        return row

    def set_etag(self, repo, path, etag, body, url):
        """Remember ``(etag, body, url)`` for ``(repo, path)`` (`body` may be None)."""
        self._rows[(repo, path)] = (etag, body, url)


def gh_auth_token_source():
    """A token source over `gh auth token`, fetched once and cached in memory.

    The subprocess runs lazily on the first request, not at build
    time, so building a transport never shells out. The token is
    never written, logged, or placed in an argument list: it only
    rides the `Authorization` header the transport sets itself. The
    fetch runs past the agent-`gh` shim (`gh.run_past_shim`): `auth
    token` is refused for every shim role, so resolving `gh` by name
    would fail wherever the shim sits on PATH with a session. (872)
    """
    cache = {}

    def source():
        if "token" not in cache:
            try:
                out = gh.run_past_shim(["auth", "token"])
            except gh.GhError as err:
                raise gh.GhError(
                    "other",
                    f"github login is not usable ({err}); refresh it and retry",
                ) from err
            token = (out or "").strip()
            if not token:
                raise gh.GhError(
                    "other", "gh auth token printed nothing; refresh the login and retry"
                )
            cache["token"] = token
        return cache["token"]

    return source


def _split_field(word):
    """``(kind, name, value)`` for one ``-f``/``-F`` word, else None."""
    for kind in ("-f", "-F", "--field", "--raw-field"):
        if word == kind:
            return kind, None, None
        if word.startswith(kind + "="):
            word = word[len(kind) + 1 :]
            break
    else:
        if word[:2] in ("-f", "-F") and len(word) > 2:
            kind, word = word[:2], word[2:]
        else:
            return None
    name, sep, value = word.partition("=")
    if not sep or not name:
        return None
    return kind, name, value


def _assign(target, name, value):
    """One ``name=value`` flag into the JSON body under construction.

    Mirrors ``gh._variable_flags`` in reverse: ``a`` sets a scalar,
    ``a[]`` appends to a list, ``a[b]`` sets a nested key, and
    ``a[][b]`` appends to (or fills) a list of objects, at any
    depth (``a[b][c]``, ``a[][b][c]``, ``a[b][]``).
    """
    segments: list = []
    bracket = name.find("[")
    if bracket == -1:
        target[name] = value
        return
    segments.append(name[:bracket])
    rest = name[bracket:]
    while rest:
        if not rest.startswith("[") or "]" not in rest:
            target[name] = value
            return
        inner, _, rest = rest[1:].partition("]")
        segments.append(None if inner == "" else inner)
    _assign_path(target, segments, value)


def _assign_path(target, segments, value):
    """Walk ``segments`` (a base key plus bracket groups) setting ``value``.

    ``None`` is a ``[]`` group: with nothing after it, append to the
    list; followed by more groups, fill the last object in the list
    (or start a new one) and recurse into it. Anything else is a
    ``[key]`` group: descend into the nested object. Shapes that no
    longer match their container (a list group on a scalar, a key
    group on a list) fail closed instead of reshaping stored data.
    """
    if isinstance(target, list):
        if not segments or segments[0] is not None:
            return
        if len(segments) == 1:
            target.append(value)
            return
        after = segments[1]
        if (
            after is not None
            and target
            and isinstance(target[-1], dict)
            and after not in target[-1]
        ):
            _assign_path(target[-1], segments[1:], value)
        elif after is not None:
            fresh: dict = {}
            target.append(fresh)
            _assign_path(fresh, segments[1:], value)
        else:
            fresh_list: list = []
            target.append(fresh_list)
            _assign_path(fresh_list, segments[1:], value)
        return
    key = segments[0]
    if len(segments) == 1:
        if isinstance(target, dict):
            target[key] = value
        return
    coming = segments[1]
    if coming is None:
        items = target.setdefault(key, []) if isinstance(target, dict) else None
        if not isinstance(items, list):
            return
        if len(segments) == 2:
            items.append(value)
            return
        after = segments[2]
        if after is not None and items and isinstance(items[-1], dict) and after not in items[-1]:
            _assign_path(items[-1], segments[2:], value)
        elif after is not None:
            fresh: dict = {}
            items.append(fresh)
            _assign_path(fresh, segments[2:], value)
        else:
            fresh_list: list = []
            items.append(fresh_list)
            _assign_path(fresh_list, segments[2:], value)
        return
    nested = target.setdefault(key, {}) if isinstance(target, dict) else None
    if isinstance(nested, dict):
        _assign_path(nested, segments[1:], value)


def _shown(word):
    """One refused word for a message, its environment value hidden."""
    return cmdtext.redact([word])[0]


def _parse_args(args):
    """``(method, path, body, jq)`` for one ``gh api`` argv, else `GhError`.

    Only the shapes the adapters emit are supported: a bare path
    (GET, or POST when field flags ride along, the way `gh` sends
    fields), an explicit ``--method``/``-X`` method, ``-f``/``-F``
    field flags as the JSON body, the ``graphql`` path with its query
    and variables, and a trailing ``--jq`` selector for the one reader
    that post-processes client-side. Anything else (``repo create``,
    ``--input`` files, unknown flags) fails closed instead of
    guessing: there is no per-call fallback, the transport is
    selected once per entry.
    """
    words = [str(word) for word in (args or [])]
    if len(words) < 2 or words[0] != "api":
        raise gh.GhError(
            "other", f"transport does not run {cmdtext.redact(args)!r}: want a `gh api` call"
        )
    rest = list(words[1:])
    if rest and rest[0] in ("-i", "--include"):
        rest = rest[1:]
    method = None
    fields = []
    path = None
    jq = None
    index = 0
    while index < len(rest):
        word = rest[index]
        if word in ("--method", "-X") and index + 1 < len(rest):
            method = rest[index + 1]
            index += 2
            continue
        if word.startswith("--method="):
            method = word[len("--method=") :]
            index += 1
            continue
        if word.startswith("-X") and len(word) > 2:
            method = word[2:]
            index += 1
            continue
        parsed = _split_field(word)
        if parsed is not None:
            kind, inline_name, inline_value = parsed
            if inline_name is not None:
                fields.append((kind, inline_name, inline_value))
            elif index + 1 < len(rest):
                following = _split_field(kind + "=" + rest[index + 1])
                if following is None:
                    raise gh.GhError(
                        "other", f"transport cannot parse field flag in {cmdtext.redact(args)!r}"
                    )
                fields.append(following)
                index += 1
            else:
                raise gh.GhError(
                    "other", f"transport cannot parse field flag in {cmdtext.redact(args)!r}"
                )
            index += 1
            continue
        if word == "--jq" and index + 1 < len(rest):
            jq = rest[index + 1]
            index += 2
            continue
        if word.startswith("--jq="):
            jq = word[len("--jq=") :]
            index += 1
            continue
        if path is None and not word.startswith("-"):
            path = word
            index += 1
            continue
        raise gh.GhError(
            "other",
            f"transport does not run {cmdtext.redact(args)!r}: unsupported flag {_shown(word)!r}",
        )
    if path is None:
        raise gh.GhError("other", f"transport does not run {cmdtext.redact(args)!r}: no API path")
    if method is None:
        method = "POST" if fields else "GET"
    given, method = method, method.upper()
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise gh.GhError(
            "other", f"transport does not run {cmdtext.redact(args)!r}: method {_shown(given)!r}"
        )
    body = None
    if fields:
        if method == "GET":
            query = urllib.parse.urlencode([(name, value) for _, name, value in fields], doseq=True)
            path = f"{path}&{query}" if "?" in path else f"{path}?{query}"
        else:
            payload: dict = {}
            for kind, name, value in fields:
                if kind in ("-F", "--field"):
                    try:
                        decoded = json.loads(value)
                    except ValueError:
                        raise gh.GhError(
                            "other", f"transport cannot parse typed field {name!r}"
                        ) from None
                    _assign(payload, name, decoded)
                else:
                    _assign(payload, name, value)
            body = json.dumps(payload)
    return method, path, body, jq


def _apply_jq(payload, expr):
    """The ``--jq`` selector the one reader needs: dotted string fields.

    Only ``.name`` and ``.a.b`` descents are supported; a missing
    value reads as ``"null"``, the way `gh` prints a null selector.
    Anything else fails closed instead of guessing a projection.
    """
    if not isinstance(expr, str) or not expr.startswith(".") or " " in expr:
        raise gh.GhError("other", f"transport cannot apply --jq {_shown(expr)!r}")
    current = payload
    for part in expr[1:].split("."):
        if not isinstance(current, dict) or part not in current:
            return "null"
        current = current[part]
    if isinstance(current, str):
        return current
    if current is None:
        return "null"
    return json.dumps(current)


def _etag_key(repo, path, variables):
    """The cache identity for one request: ``(repo, key)``.

    REST keys are the request path minus the ``since`` parameter (the
    feed cursor only moves forward, so a 304 against the stored
    version covers any newer cursor). GraphQL POSTs share one URL, so
    they key on the query hash plus sorted variables instead.
    """
    if path == "graphql":
        owner = variables.get("owner")
        name = variables.get("name")
        key_repo = (
            repo
            if repo
            else (
                f"{owner}/{name}"
                if isinstance(owner, str) and isinstance(name, str) and owner and name
                else ""
            )
        )
        digest = hashlib.sha1(
            json.dumps(variables, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        return key_repo, f"graphql#{digest}"
    base, mark, query = path.partition("?")
    if not mark:
        return repo, path
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)]
    kept = [(k, v) for k, v in kept if k != "since"]
    if len(kept) == len(query.split("&")):
        return repo, path
    return repo, base + ("?" + urllib.parse.urlencode(kept) if kept else "")


def _repo_of(path):
    """The ``owner/name`` behind a ``repos/...`` path, else ``""``."""
    parts = path.split("?", 1)[0].split("/")
    if len(parts) >= 3 and parts[0] == "repos" and parts[1] and parts[2]:
        return f"{parts[1]}/{parts[2]}"
    return ""


def _response_text(raw):
    return raw.decode("utf-8", errors="replace")


class HttpTransport:
    """The shared keep-alive transport over ``run(args)``.

    One instance serves a whole pass (every entry and the pass forge),
    so one token subprocess and one keep-alive set cover all of its
    reads. `token` is an injected bearer token (tests); `token_source`
    is a no-argument callable returning one (production builds it over
    ``gh auth token``); with neither, the default source runs. The
    first of the three wins, and the winner runs once per transport.
    `etags` is the etag mapping (the
    store-backed one in production, memory here and in tests).
    `connection_factory` builds the connection per host (tests inject
    a fake or point at loopback). `spent` counts fresh reads and
    `revalidated` counts 304s, so the pass's savings are counted
    separately from the requests it still spends; the pass owner prints
    the split with the pass summary. `pacer` is the bucket the
    pass meters (tests inject a fake): paced answers note their
    reported rate-limit headers on it, the way `paced_run` notes the
    subprocess path's `-i` headers on its own pacer. None keeps the
    shared bucket, so callers that meter that bucket thread nothing.
    """

    def __init__(
        self, *, token=None, token_source=None, etags=None, connection_factory=None, pacer=None
    ):
        if token is not None:
            inner = lambda: token
        elif token_source is not None:
            inner = token_source
        else:
            inner = gh_auth_token_source()
        cache: dict = {}

        # One token per transport (one pass): the source runs lazily
        # on the first request, whatever backs it.
        def source():
            if "token" not in cache:
                # A stray newline would break the header value on the
                # wire; the login is a token, never text with spaces.
                cache["token"] = inner().strip()
            return cache["token"]

        self._token_source = source
        self._etags = etags if etags is not None else MemoryEtags()
        if connection_factory is not None:
            self._connection_factory = connection_factory
        else:
            self._connection_factory = lambda host: http.client.HTTPSConnection(
                host, timeout=gh.GH_TIMEOUT_S
            )
        self._conns = {}
        self.spent = 0
        self.revalidated = 0
        #: Whether the last call served its answer from the stored body
        #: after a 304: the paced runners read this after a success to
        #: refund the upfront full cost down to the not-modified
        #: charge. Any other answer (a fresh body, a refetch, an
        #: error) leaves it false, so only a pure cache serve earns
        #: the discount.
        self.last_not_modified = False
        self._pacer = pacer

    def _conn(self, timeout):
        """The shared connection, with the call's timeout applied.

        None reads as blocking, matching `gh.run` (None waits
        unbounded); the factory default covers new connections.
        Single-threaded passes only: concurrent callers would race
        the shared timeout.
        """
        conn = self._conns.get(API_HOST)
        if conn is None:
            conn = self._connection_factory(API_HOST)
            self._conns[API_HOST] = conn
        conn.timeout = timeout
        return conn

    def _drop(self):
        conn = self._conns.pop(API_HOST, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self):
        """Drop the pass's keep-alive connections (tests and long-lived hosts)."""
        for host in list(self._conns):
            try:
                self._conns.pop(host).close()
            except Exception:
                pass

    def __call__(self, args, timeout=gh.GH_TIMEOUT_S, paced=False):
        """The seam: the transport instance runs where `run` is injected."""
        return self.run(args, timeout=timeout, paced=paced)

    def run(self, args, timeout=gh.GH_TIMEOUT_S, paced=False):
        """Run one ``gh api`` call over the shared connection.

        Same signature as ``gh.run`` (``paced`` is accepted and
        ignored: pacing wraps this seam from outside). Returns stdout
        on success and raises ``GhError`` on failure, like the runner
        it replaces.
        """
        method, path, body, jq = _parse_args(args)
        self.last_not_modified = False
        if method == "GET" and path == "graphql":
            raise gh.GhError(
                "other", f"transport does not run {cmdtext.redact(args)!r}: no GET graphql"
            )
        if path == "graphql":
            request_path, payload = self._graphql_request(body)
        else:
            request_path = "/" + path
            payload = None
        variables = json.loads(body or "{}") if path == "graphql" else {}
        repo = _repo_of(path) if path != "graphql" else ""
        conditional = (method == "GET" and path.startswith("repos/")) or path == "graphql"
        key = _etag_key(repo, path, variables) if conditional else None
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "korapy (stdlib transport)",
        }
        if gh.stop_requested():
            raise gh.GhError("unavailable", "stop requested before the GitHub call; retry later")
        headers["Authorization"] = f"Bearer {self._token_source()}"
        data = body if payload is None else payload
        if data is not None:
            headers["Content-Type"] = "application/json"
        fingerprint = payload if path == "graphql" else path
        stored = self._etags.get_etag(*key) if key is not None else (None, None, "")
        etag, cached, stored_url = stored
        if etag and cached is not None and stored_url == fingerprint:
            # Only when the stored row holds a servable body fetched
            # from this exact URL (an oversize body stores none, and a
            # new cursor or resync changes the URL): otherwise a
            # conditional read would 304 and then refetch, costing two
            # calls where a plain GET costs one. The 304-refetch path
            # below stays as the unsolicited-304 safety net.
            headers["If-None-Match"] = etag
        resource = "graphql" if path == "graphql" else "core"
        status, response_headers, raw = self._exchange(method, request_path, data, headers, timeout)
        if paced:
            gh.note_transport_headers(response_headers, resource, pacer=self._pacer)
        if status == 304:
            self.revalidated += 1
            # Serve the stored body only when the request repeats the
            # stored URL: a resync (no `since`) must never serve a feed
            # page stored from a `since`-filtered fetch, or its
            # absent-marking would drop rows the subset never named.
            # Anything else refetches unconditionally once (always a
            # 200, so this terminates) instead of serving blind.
            if cached is not None and stored_url == fingerprint:
                self.last_not_modified = True
                return self._select(cached, jq)
            status, response_headers, raw = self._exchange(
                method, request_path, data, headers, timeout, fresh=True
            )
            if paced:
                gh.note_transport_headers(response_headers, resource, pacer=self._pacer)
            if status == 304:
                raise gh.GhError(
                    "other", f"github api {method} {path} answered 304 with no condition"
                )
        if 200 <= status < 300:
            self.spent += 1
            text = _response_text(raw)
            response_etag = _header(response_headers, "etag")
            if key is not None and response_etag:
                if len(raw) <= MAX_CACHED_BODY:
                    self._etags.set_etag(key[0], key[1], response_etag, text, fingerprint)
                else:
                    self._etags.set_etag(key[0], key[1], response_etag, None, fingerprint)
            return self._select(text, jq)
        raise self._failure(method, path, status, raw, response_headers)

    def _select(self, text, jq, raw_text=None):
        if jq is None:
            return text
        try:
            payload = json.loads(text)
        except ValueError as err:
            raise gh.GhError("other", f"transport cannot apply --jq: not JSON ({err})") from err
        return _apply_jq(payload, jq)

    def _graphql_request(self, body):
        """``(request path, payload)`` for one ``api graphql`` argv body."""
        try:
            fields = json.loads(body or "{}")
        except ValueError as err:
            raise gh.GhError("other", f"transport cannot parse graphql fields ({err})") from err
        if not isinstance(fields, dict) or not isinstance(fields.get("query"), str):
            raise gh.GhError("other", "transport graphql call names no query")
        query = fields.pop("query")
        return "/graphql", json.dumps({"query": query, "variables": fields})

    def _exchange(self, method, request_path, data, headers, timeout, fresh=False):
        """``(status, headers, raw)`` over keep-alive, reconnecting once.

        A dropped keep-alive connection retries once for GETs only: a
        retried write could land twice, so a write on a dead
        connection fails closed instead. `fresh` drops the connection
        and the conditional header: the unconditional refetch after a
        304 with no servable body.
        """
        if fresh:
            self._drop()
            headers = {k: v for k, v in headers.items() if k != "If-None-Match"}

        def once():
            conn = self._conn(timeout)
            quoted = urllib.parse.quote(request_path, safe="/:?&=%@")
            encoded = data.encode("utf-8") if isinstance(data, str) else data
            conn.request(method, quoted, body=encoded, headers=headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()

        try:
            return once()
        except (
            ConnectionResetError,
            BrokenPipeError,
            http.client.RemoteDisconnected,
            http.client.ResponseNotReady,
        ):
            self._drop()
            if method != "GET":
                raise gh.GhError(
                    "unavailable", "the GitHub connection dropped mid-write; retry later"
                ) from None
            try:
                conn = self._conn(timeout)
                quoted = urllib.parse.quote(request_path, safe="/:?&=%@")
                encoded = data.encode("utf-8") if isinstance(data, str) else data
                conn.request(method, quoted, body=encoded, headers=headers)
                response = conn.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            except gh.GhError:
                raise
            except Exception as err:
                self._drop()
                raise gh.GhError("unavailable", f"github call failed ({err})") from err
        except Exception as err:
            if isinstance(err, gh.GhError):
                raise
            self._drop()
            raise gh.GhError("unavailable", f"github call failed ({err})") from err

    def _failure(self, method, path, status, raw, response_headers):
        """One failed answer as the `GhError` the adapters already map on.

        The text carries the provider's ``(HTTP status)`` marker, so
        the adapter classifiers (404-as-missing, 422 already-exists,
        merge refusals) keep matching, plus the rate-limit wording
        and the ``Retry-After`` seconds the retry helper reads.
        """
        text = _response_text(raw)
        snippet = text if len(text) <= 300 else text[:300] + "..."
        suffix = ""
        if status in (403, 429):
            wait = _retry_after_s(response_headers)
            if wait is not None:
                suffix = f" (retry after {wait:g}s)"
        if status == 401:
            return gh.GhError(
                "unavailable",
                f"github api {method} {path} failed (HTTP 401): {snippet}: "
                "the token was refused; refresh the login and retry",
                output=text,
            )
        kind = "unavailable" if gh.is_rate_limited(text) else "other"
        return gh.GhError(
            kind,
            f"github api {method} {path} failed (HTTP {status}): {snippet}{suffix}",
            output=text,
        )


def _header(headers, name):
    for key, value in headers.items():
        if str(key).lower() == name:
            return value
    return None


def _retry_after_s(headers):
    """The ``Retry-After`` seconds of a rate-limit answer, else None."""
    value = _header(headers, "retry-after")
    if value is None:
        return None
    try:
        wait = float(str(value).strip())
    except ValueError:
        return None
    if wait != wait or wait < 0:  # NaN or negative: never a wait
        return None
    return wait
