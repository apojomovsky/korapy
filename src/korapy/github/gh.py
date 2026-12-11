"""The only module that touches a subprocess. Everything else is pure.

`run` tracks its in-flight `gh` child so a SIGTERM landing mid-pass can
kill it instead of waiting it out: a daemon loop flags `request_stop`
from its signal handler and every later `run`
self-terminates until the process exits.
"""

import fcntl
import json
import math
import os
import re
import signal
import subprocess
import threading
import time

from korapy import prose, settings

_active_lock = threading.Lock()
_active_procs = set()
_stop = threading.Event()
#: communicate() quantum: only caps the wait, a finishing child returns
#: at once. _KILL_AFTER_S bounds the SIGTERM grace before SIGKILL.
_POLL_S = 0.5
_KILL_AFTER_S = 5.0
GH_TIMEOUT_S = 30
_SCOPE_PHRASES = ("missing required scopes",)
#: Single-token markers that also occur inside repo names, URLs, and issue
#: refs (`scope-tool`, `#502`). They match only standing alone: the
#: guards are the characters that can glue a marker into a name, path, or
#: ref (word chars plus `-` for repo names, `/` for owner/repo and URLs,
#: `#` for issue refs). Multi-word markers carry their own spaces, which
#: never appear in a repo name, so they stay plain substrings.
_NAME_GLUE = "A-Za-z0-9_/#-"
_SCOPE_TOKENS = (r"scopes?", "insufficient")
_UNAVAILABLE_PHRASES = ("connection refused", "dial tcp", "no such host", "temporarily unavailable")
_UNAVAILABLE_TOKENS = ("timeout", "502", "503", "504")
#: GitHub's rate-limit wording (REST, GraphQL, secondary limits). A rate-limited
#: call is retryable once the budget resets, never a usage error, so it is
#: "unavailable" (API, exit 3) rather than "other" (config, exit 4).
_RATE_LIMIT_PHRASES = ("rate limit", "abuse detection")
#: `ratelimit` is the fused spelling; `rate_limited` is the GraphQL error
#: `type`, which carries underscores where a REST answer has spaces.
_RATE_LIMIT_TOKENS = ("ratelimit", "rate_limited")


def _anchored(token: str) -> "re.Pattern[str]":
    """A token matcher that ignores the token inside names/paths/refs."""
    return re.compile(r"(?<![%s])%s(?![%s])" % (_NAME_GLUE, token, _NAME_GLUE), re.IGNORECASE)


_SCOPE_RES = tuple(_anchored(token) for token in _SCOPE_TOKENS)
_UNAVAILABLE_RES = tuple(_anchored(token) for token in _UNAVAILABLE_TOKENS)
_RATE_LIMIT_RES = tuple(_anchored(token) for token in _RATE_LIMIT_TOKENS)
#: Bucket markers for rate_limit_kind: a secondary answer carries no
#: usable reset, and a GraphQL answer names its keyword or its error `type`.
#: Single tokens, so they use the same anchored matchers as above.
_SECONDARY_RES = (_anchored("secondary"), _anchored("abuse"))
_GRAPHQL_RES = (_anchored("graphql"), _anchored("rate_limited"))


class GhError(Exception):
    """A `gh` invocation failed. `kind` classifies it for the caller's exit code.

    `output` carries whatever the child printed to stdout before failing:
    `gh api graphql` prints the response body there even when GraphQL
    `errors` entries make it exit non-zero, so an adapter that decides
    from the body reads it here instead of losing it to the raise.
    """

    def __init__(self, kind: str, message: str, output: str = ""):
        super().__init__(message)
        self.kind = kind
        self.output = output


def is_rate_limited(text: str | None) -> bool:
    low = (text or "").lower()
    if any(m in low for m in _RATE_LIMIT_PHRASES):
        return True
    return any(rx.search(text or "") is not None for rx in _RATE_LIMIT_RES)


def rate_limit_kind(text: str | None) -> str | None:
    """Which bucket tripped: "secondary", "graphql", "rest", or None.

    None when the text names no rate limit. Secondary first, since an abuse
    answer can also carry primary wording. GraphQL next, on its keyword or
    its error `type`; anything else rate-limited is a REST primary answer.
    """
    if not is_rate_limited(text):
        return None
    if any(rx.search(text or "") is not None for rx in _SECONDARY_RES):
        return "secondary"
    if any(rx.search(text or "") is not None for rx in _GRAPHQL_RES):
        return "graphql"
    return "rest"


def classify_error(stderr: str) -> str:
    """One bucket for a ``gh`` failure: ``"unavailable"``, ``"scope"`` or ``"other"``.

    Pure over the diagnosis text: rate-limit wording is retryable
    (``"unavailable"``), a missing-token-scope wording is a login the
    operator must refresh (``"scope"``), and anything else is a usage
    or configuration error (``"other"``). The doctor's scope row keys
    on this one classifier, never on a second matcher.
    """
    if is_rate_limited(stderr):
        return "unavailable"
    low = stderr.lower()
    if any(m in low for m in _SCOPE_PHRASES):
        return "scope"
    if any(rx.search(stderr) is not None for rx in _SCOPE_RES):
        return "scope"
    if any(m in low for m in _UNAVAILABLE_PHRASES):
        return "unavailable"
    if any(rx.search(stderr) is not None for rx in _UNAVAILABLE_RES):
        return "unavailable"
    return "other"


def _signal_group(proc, sig):
    """Signal the child's process group, else the child itself.

    `run` starts each child as a session leader, so grandchildren die
    with it and no pipe-holder outlives the stop to wedge communicate().
    Never raises.
    """
    pid = getattr(proc, "pid", None)
    if pid:
        try:
            os.killpg(pid, sig)
            return
        except (OSError, TypeError, ValueError):
            pass
    try:
        proc.send_signal(sig)
    except (OSError, TypeError, ValueError, AttributeError):
        pass


def request_stop():
    """Flag shutdown and SIGTERM every in-flight `gh` child.

    The flag is sticky for the process lifetime: the daemon exits right
    after, so no later `run` should block again. Returns the number of
    children signaled. Never raises. The lock is taken without blocking
    so a signal handler calling this while the guarded section runs
    cannot deadlock; a child registered concurrently self-terminates on
    the flag right after registering (see `run`).
    """
    _stop.set()
    if _active_lock.acquire(blocking=False):
        try:
            procs = list(_active_procs)
        finally:
            _active_lock.release()
    else:
        return 0
    count = 0
    for proc in procs:
        _signal_group(proc, signal.SIGTERM)
        count += 1
    return count


def stop_requested():
    """Whether `request_stop` flagged a shutdown."""
    return _stop.is_set()


def clear_stop():
    """Drop the shutdown flag and forget tracked children (tests only)."""
    _stop.clear()
    with _active_lock:
        _active_procs.clear()


def _real_gh() -> str:
    """Absolute path of the real `gh` past every korapy wrapper, or raise `unavailable`.

    Falling back to `gh` on PATH could re-enter the shim itself, so a
    miss surfaces instead of running. (872)
    """
    # Function-local import: ghshim imports this module, and the
    # `_log_call` precedent keeps the edge out of module scope.
    from korapy.github import ghshim

    try:
        resolved = ghshim.real_gh_path()
    except Exception:
        resolved = None
    if resolved is None:
        raise GhError("unavailable", "no real gh on PATH (only korapy wrappers resolve)")
    return resolved


def _exec(
    binary: str, child_args: list[str], timeout: float | None
) -> "tuple[str, str, int | None]":
    """Run `binary` with `child_args`, stop-aware; return `(stdout, stderr, returncode)`."""
    proc = subprocess.Popen(
        [binary, *child_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env=None,
    )
    with _active_lock:
        _active_procs.add(proc)
    try:
        if _stop.is_set():
            # A stop flagged between spawn and register (or before the
            # spawn): do not block on a child nobody will kill.
            _signal_group(proc, signal.SIGTERM)
        stdout, stderr = _communicate_stop_aware(proc, timeout)
    finally:
        with _active_lock:
            _active_procs.discard(proc)
    return stdout, stderr, proc.returncode


def run_past_shim(
    args: list[str], timeout: float | None = GH_TIMEOUT_S, caller: str = "drive"
) -> str:
    """Run `args` against the real `gh` past every korapy wrapper.

    For korapy's own calls that must survive an agent session on PATH:
    `auth token` is refused for every shim role, so `run` by name would
    fail wherever the shim sits on PATH with a session, while the paced
    runner's `-i` headers would corrupt a non-`api` answer. Raises
    `unavailable` when no real binary resolves, the same as the paced
    runner, instead of falling back to `gh` on PATH. Every attempt
    appends one redacted line to the shared call log with `paced=False`,
    the way the shim would have logged it, so the bypass never hides
    volume from `gh-calls`. (872)
    """
    argv = list(args)
    shape = _rest_shape(argv)
    start = time.monotonic()
    try:
        binary = _real_gh()
    except GhError as err:
        _log_call(
            argv,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=is_rate_limited(str(err)),
            paced=False,
        )
        raise
    except Exception:
        _log_call(
            argv,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
            paced=False,
        )
        raise
    try:
        stdout, stderr, returncode = _exec(binary, argv, timeout)
    except GhError as err:
        _log_call(
            argv,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=is_rate_limited(str(err)),
            paced=False,
        )
        raise
    except Exception:
        _log_call(
            argv,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
            paced=False,
        )
        raise
    if returncode != 0:
        err = (stderr or "").strip()
        _log_call(
            argv,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=is_rate_limited(err),
            paced=False,
        )
        raise GhError(classify_error(err), err or f"gh exited {returncode}", output=stdout or "")
    _log_call(
        argv,
        caller=caller,
        shape=shape,
        exit_code=0,
        duration_s=time.monotonic() - start,
        throttled=False,
        paced=False,
    )
    return stdout


def run(args: list[str], timeout: float | None = GH_TIMEOUT_S, paced: bool = False) -> str:
    """Run `gh` with `args`. Raises GhError on a non-zero exit or a stall.

    `paced` runs the real `gh` directly, never the agent-unit shim: only
    `graphql` and `paced_run` set it, since they already charged the
    shared bucket (and cool down on errors) upstream. The runner resolves
    the real binary past every korapy wrapper, so no exported variable
    can exempt a call from the shim's role allow list (872); when no
    real binary resolves it raises `unavailable` instead of falling back
    to `gh` on PATH, which could be the shim itself. Korapy's own
    non-`api` calls that must survive the shim (the token fetch) use
    `run_past_shim` instead, which resolves the same way without the
    `-i` headers. Every other caller leaves `paced` unset and runs `gh`
    on PATH as usual.
    """
    # Session leader: stop signals reach the whole group, and an
    # interactive Ctrl-C no longer lands on `gh` directly (it exits on
    # the closing pipe instead).
    # A paced call asks for the rate-limit headers (`gh api -i`): this
    # subprocess seam is the one place they are captured, split off
    # the body, and noted on the shared bucket, so every paced caller
    # (REST and GraphQL alike) learns what the provider reported.
    child_args = _include_args(args) if paced else list(args)
    binary = _real_gh() if paced else "gh"
    stdout, stderr, returncode = _exec(binary, child_args, timeout)
    if paced:
        stdout = _note_run_headers(child_args, stdout or "")
    if returncode != 0:
        err = (stderr or "").strip()
        raise GhError(classify_error(err), err or f"gh exited {returncode}", output=stdout or "")
    return stdout


def _communicate_stop_aware(proc, timeout):
    """communicate(), escalating to SIGKILL when stopped.

    The poll quantum only caps the wait; a normally finishing child
    returns at once. After `request_stop` the child gets SIGTERM (sent
    by the flagger) plus SIGKILL here when it still lingers past
    _KILL_AFTER_S: a SIGTERM-ignoring child must not hold the stop past
    a few seconds. Past the overall `timeout` (None waits unbounded,
    like `run watch` needs) the group is killed and the stall
    raises GhError, matching the old `subprocess.run(timeout=...)`.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        quantum = _POLL_S
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _signal_group(proc, signal.SIGKILL)
                raise GhError("unavailable", f"gh timed out after {timeout}s")
            quantum = min(quantum, remaining)
        try:
            return proc.communicate(timeout=quantum)
        except subprocess.TimeoutExpired:
            if not _stop.is_set():
                continue
            _signal_group(proc, signal.SIGTERM)
            try:
                return proc.communicate(timeout=_KILL_AFTER_S)
            except subprocess.TimeoutExpired:
                _signal_group(proc, signal.SIGKILL)
                return proc.communicate()


#: GraphQL pacing. GitHub's secondary limit is 2000
#: secondary points per minute per account for the GraphQL endpoint (900
#: for REST, 100 concurrent shared by both, plus CPU and content caps);
#: the primary budget is 5000 points per hour. Both are shared by every
#: process on the machine, so the pacer is one token bucket in a file.
#: Secondary points differ from primary points: a GraphQL read costs 1
#: and a mutation 5, whatever the primary cost (URL below).
#: https://docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api
GRAPHQL_CALL_COST = 3.0
#: Secondary cost of a GraphQL mutation (primary cost is ~1, so this is
#: conservative on both scales).
GRAPHQL_MUTATION_COST = 5.0
#: Sustained use caps at 3600 points per hour (72% of the primary
#: budget), leaving the rest for traffic outside the bucket. The one
#: capacity literal lives here: `DEFAULT_BUCKET_CAPACITY` below names
#: the same points for the settings layer (a test pins the two
#: together with the pass allowance), so a pass that spent its whole
#: allowance still fits the bucket, while a smaller bucket fails loop
#: reads at the reserve and starves the later steps.
GRAPHQL_CAPACITY = 330.0
GRAPHQL_REFILL_PER_MIN = 60.0
GRAPHQL_MAX_WAIT_S = 120.0
GRAPHQL_COOLDOWN_S = 60.0
GRAPHQL_MAX_COOLDOWN_S = 3600.0
#: The two bucket classes: the drive's bookkeeping reads are "loop",
#: agent calls and forge-action calls (PR create, merge, comment) are
#: "agent". Loop reads stop at the reserve below; agent calls spend it.
LOOP_PRIORITY = "loop"
AGENT_PRIORITY = "agent"
#: Points of each resource sub-balance kept for agent and forge-action
#: calls. A loop-class acquire that would dip into it fails fast
#: instead of waiting, so the step stops early and the remainder
#: carries to the next pass. Thirty points cover several productive
#: actions at once (a merge spends about eight, a comment about
#: seven, an agent `gh pr create` about seven) while leaving the
#: loop three quarters of the bucket for its own reads.
LOOP_RESERVE_POINTS = 30.0
#: Secondary costs of REST calls (1 for GET/HEAD, 5 for mutative verbs).
REST_READ_COST = 1.0
REST_WRITE_COST = 5.0
#: The primary points a full GitHub budget reports (5000 per hour for
#: both REST core and GraphQL): `note_reported` maps a reported
#: remaining count from these points onto bucket units.
REPORTED_LIMIT = 5000.0
#: The pacer state key per reported resource ("rest" is the REST word).
_RESOURCE_KEYS = {"core": "core_tokens", "rest": "core_tokens", "graphql": "graphql_tokens"}
#: The cumulative charged-points key per resource: what the bucket
#: metered out over the state file's life, so the doctor can print
#: charged vs measured calls. Unknown resources fold into the
#: GraphQL counter, the way unknown balances fold into its default.
_CHARGED_KEYS = {"core": "charged_core", "rest": "charged_core", "graphql": "charged_graphql"}
#: The bucket-capacity setting: points the shared bucket holds. The
#: default fits one full pass's read allowance plus the reserve, so a
#: normal pass never fails at the reserve on a full bucket; the
#: drive pass refuses to start (exit 4) when the configured capacity
#: cannot hold the pass allowance plus the reserve.
BUCKET_CAPACITY_SETTING = "github.bucket_capacity"
#: The default capacity: the default pass allowance (300) plus the
#: loop reserve (30), naming `GRAPHQL_CAPACITY` above instead of
#: repeating its literal. It duplicates `drive.DEFAULT_REST_MAX_CALLS`
#: because the settings layer owns each default beside its check and
#: `gh` cannot import the drive; `tests/test_github_bucket.py` pins
#: all three together, so change them at once.
DEFAULT_BUCKET_CAPACITY = int(GRAPHQL_CAPACITY)
#: The refill-rate setting: points a minute the shared bucket refills.
#: The pass's read allowance spends against this bucket rate, so a
#: refill slower than a pass spends reads starves the later projects.
REFILL_SETTING = "github.refill_per_min"
#: The default refill: unchanged from the hard-coded bucket rate.
DEFAULT_REFILL_PER_MIN = 60


def _check_refill_per_min(value):
    """One configured refill rate for the settings layer.

    A positive integer, and no faster than the account's hourly
    budget sustains over an hour: refilling past the reported limit
    within one hour only spends a budget the provider never granted.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"must be an integer, not {value!r}")
    if value < 1:
        raise ValueError(f"must refill at least 1 point a minute, not {value!r}")
    if value * 60 > REPORTED_LIMIT:
        most = int(REPORTED_LIMIT // 60)
        raise ValueError(
            "must not exceed the hourly budget over an hour "
            f"({REPORTED_LIMIT:g} points an hour allows at most {most}/min)"
        )
    return value


def _check_bucket_capacity(value) -> int:
    """One configured bucket capacity for the settings layer.

    A positive integer, and larger than the reserve kept for agent
    and forge-action calls: a bucket at or below the reserve could
    never serve a loop read, so it is a configuration error, not a
    bucket. The drive pass additionally refuses a capacity below its
    own allowance plus the reserve, where both settings meet.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"must be an integer, not {value!r}")
    if value <= int(LOOP_RESERVE_POINTS):
        raise ValueError(
            f"must hold more than the {LOOP_RESERVE_POINTS:g}-point reserve "
            f"kept for agent calls, not {value!r} "
            f"(one normal pass needs {DEFAULT_BUCKET_CAPACITY})"
        )
    return value


settings.register(
    BUCKET_CAPACITY_SETTING,
    int,
    DEFAULT_BUCKET_CAPACITY,
    "points the shared GitHub bucket holds (at least one pass's "
    "drive.rest_max_calls plus the agent reserve; smaller fails the "
    "pass at the reserve, so the pass refuses to start instead)",
    check=_check_bucket_capacity,
)


settings.register(
    REFILL_SETTING,
    int,
    DEFAULT_REFILL_PER_MIN,
    "points a minute the shared GitHub bucket refills (the bucket rate "
    "the pass's read allowance spends against; more than the hourly "
    "budget sustains over an hour is a configuration error)",
    check=_check_refill_per_min,
)


def refill_per_min(resolved=None) -> int:
    """The effective refill rate: the one reader of `github.refill_per_min`.

    `resolved` is a settings `Resolved` when the caller already has
    one. Without one the value is resolved live through the settings
    layers (host config, the ops root above the working directory,
    the environment), like every other setting, so a configured rate
    reaches every paced caller. A settings file that cannot be read
    falls back to the built-in default: the seam must never break a
    `gh` call over a settings read, and the caller's own settings
    load reports the same file's error at its own gate.
    """
    if resolved is None:
        return _default_refill_per_min()
    return int(resolved[REFILL_SETTING])


#: The refill rate resolved once per process: every paced call
#: otherwise pays a live settings load (a root walk plus full
#: registry resolution). Callers that already hold a `Resolved`
#: keep passing it to `refill_per_min` instead. Tests reset the
#: cache through `reset_default_refill_per_min`.
_process_refill_per_min: int | None = None


def _default_refill_per_min() -> int:
    """The refill rate when the caller threads none: resolved once."""
    global _process_refill_per_min
    if _process_refill_per_min is None:
        try:
            resolved = settings.load(root=settings.find_root(os.getcwd()))
        except settings.SettingsError:
            return DEFAULT_REFILL_PER_MIN
        _process_refill_per_min = int(resolved[REFILL_SETTING])
    return _process_refill_per_min


def reset_default_refill_per_min() -> None:
    """Forget the cached refill rate (tests only)."""
    global _process_refill_per_min
    _process_refill_per_min = None


#: Points a not-modified (304) read charges: the provider serves the
#: answer from the request's own cache key, so the real cost is a
#: fraction of a full read, not a full point. A conditional read the
#: forge answers from the stored body refunds the upfront full cost
#: down to this amount.
NOT_MODIFIED_COST = 0.1
#: The not-modified cost setting: the reduced charge, in points, for a
#: conditional read the provider answers without a body.
NOT_MODIFIED_COST_SETTING = "github.not_modified_cost"


def _check_not_modified_cost(value) -> float:
    """One configured not-modified cost for the settings layer.

    A finite number above zero and at most one full REST read: a
    304 discount at or below nothing, or above a full read, is a
    configuration error, not a discount. The GraphQL read shares the
    same reduced charge: its stored answer is one row either way.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"must be a number, not {value!r}")
    if not math.isfinite(value) or value <= 0 or value > REST_READ_COST:
        raise ValueError(
            f"must be above zero and at most one full REST read "
            f"({REST_READ_COST:g} points), not {value!r}"
        )
    return float(value)


settings.register(
    NOT_MODIFIED_COST_SETTING,
    float,
    NOT_MODIFIED_COST,
    "points a not-modified (304) read charges (a conditional read the "
    "provider answers without a body refunds the full read cost down "
    "to this amount; at most one full REST read)",
    check=_check_not_modified_cost,
)


def not_modified_cost(resolved=None) -> float:
    """The effective not-modified cost: the one reader of `github.not_modified_cost`.

    `resolved` is a settings `Resolved` when the caller already has
    one. Without one the value is resolved live through the settings
    layers, like the refill rate, so a configured discount reaches
    every paced caller. A settings file that cannot be read falls
    back to the built-in default, the way the refill rate does: the
    seam must never break a `gh` call over a settings read, and the
    caller's own settings load reports the same file's error at its
    own gate.
    """
    if resolved is None:
        return _default_not_modified_cost()
    return _check_not_modified_cost(resolved[NOT_MODIFIED_COST_SETTING])


#: The not-modified cost resolved once per process, beside the refill
#: rate: every 304-served read otherwise pays a live settings load.
#: Tests reset the cache through `reset_default_not_modified_cost`.
_process_not_modified_cost: float | None = None


def _default_not_modified_cost() -> float:
    """The not-modified cost when the caller threads none: resolved once."""
    global _process_not_modified_cost
    if _process_not_modified_cost is None:
        try:
            resolved = settings.load(root=settings.find_root(os.getcwd()))
        except settings.SettingsError:
            return NOT_MODIFIED_COST
        try:
            _process_not_modified_cost = _check_not_modified_cost(
                resolved[NOT_MODIFIED_COST_SETTING]
            )
        except (KeyError, TypeError, ValueError):
            # No usable reading (a sparse test double, a hand-made
            # mapping): the seam must never break a `gh` call over a
            # settings read, so it falls back to the default, the way
            # an unreadable file does. A genuinely misconfigured value
            # still fails where settings load: the check runs in the
            # settings layer.
            return NOT_MODIFIED_COST
    return _process_not_modified_cost


def reset_default_not_modified_cost() -> None:
    """Forget the cached not-modified cost (tests only)."""
    global _process_not_modified_cost
    _process_not_modified_cost = None


def charge_for(outcome, cost, *, not_modified) -> float:
    """Points one answered read charges on the shared bucket. Pure.

    `outcome` is "not-modified" (a 304 served from the stored body),
    "modified" (a fresh answer) or "error" (the call went out and
    failed, so it still spent). A not-modified read charges the
    reduced `not_modified` cost; anything else charges the full
    `cost` the pacer acquired upfront. Anything else is a ValueError:
    an unknown outcome must fail the charge instead of silently
    discounting or overcharging it.
    """
    if outcome not in ("not-modified", "modified", "error"):
        raise ValueError(f"unknown read outcome {outcome!r}")
    for name, value in (("cost", cost), ("not_modified", not_modified)):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(f"{name} must be zero or more, not {value!r}")
    if outcome == "not-modified":
        return float(not_modified)
    return float(cost)


def bucket_capacity(resolved=None) -> int:
    """The effective bucket capacity: the one reader of `github.bucket_capacity`.

    `resolved` is a settings `Resolved` when the caller already has
    one. Without one the value is resolved live through the settings
    layers, like the refill rate, so a configured capacity reaches
    every paced caller. A settings file that cannot be read falls
    back to the built-in default, the way the refill rate does: the
    seam must never break a `gh` call over a settings read, and the
    caller's own settings load reports the same file's error at its
    own gate. A configured value at or below the reserve is a
    configuration error, so it raises instead of handing back a
    bucket that could never serve a loop read.
    """
    if resolved is None:
        return _default_bucket_capacity()
    return _check_bucket_capacity(int(resolved[BUCKET_CAPACITY_SETTING]))


#: The capacity resolved once per process, beside the refill rate:
#: every paced call otherwise pays a live settings load. Callers
#: that already hold a `Resolved` keep passing it to
#: `bucket_capacity` instead. Tests reset the cache through
#: `reset_default_bucket_capacity`.
_process_bucket_capacity: int | None = None


def _default_bucket_capacity() -> int:
    """The bucket capacity when the caller threads none: resolved once."""
    global _process_bucket_capacity
    if _process_bucket_capacity is None:
        try:
            resolved = settings.load(root=settings.find_root(os.getcwd()))
        except settings.SettingsError:
            return DEFAULT_BUCKET_CAPACITY
        try:
            _process_bucket_capacity = _check_bucket_capacity(
                int(resolved[BUCKET_CAPACITY_SETTING])
            )
        except (KeyError, TypeError, ValueError):
            # No usable reading (a sparse test double, a hand-made
            # mapping): the seam must never break a `gh` call over a
            # settings read, so it falls back to the default, the way
            # an unreadable file does. A genuinely misconfigured value
            # still fails where settings load: the check runs in the
            # settings layer, and the drive pass gates the cross-key
            # fit before syncing.
            return DEFAULT_BUCKET_CAPACITY
    return _process_bucket_capacity


def reset_default_bucket_capacity() -> None:
    """Forget the cached bucket capacity (tests only)."""
    global _process_bucket_capacity
    _process_bucket_capacity = None


#: A paced wait naps in slices this long, so a stop request ends it within
#: one slice; systemd's stop timeout is 90 s.
_PACING_NAP_S = 5.0
#: `gh` prints no Retry-After header, so this parses the seconds out of
#: the message text ("retry after 62", "please wait 62 seconds"). Live
#: secondary-limit answers often name no seconds ("wait a few minutes"),
#: and then the default cooldown below applies.
_RETRY_AFTER = re.compile(r"(?:retry[- ]after|\bwait\b)\D{0,4}(\d+)", re.IGNORECASE)


def retry_after_s(text: str) -> float:
    """Seconds a rate-limit answer asks for; a default when it names none."""
    match = _RETRY_AFTER.search(text or "")
    return float(match.group(1)) if match else GRAPHQL_COOLDOWN_S


class GraphqlPacer:
    """A token bucket over GraphQL points, shared machine-wide.

    State is one JSON file read and written under `flock`, so every process
    on the machine charges the same bucket. A call takes points before it
    runs (GRAPHQL_CALL_COST, more for a mutation) and sleeps while the
    bucket is short; it gives up after `max_wait_s` with
    GhError("unavailable") (exit 3, retryable). A rate-limit answer sets a
    cooldown every process honors, because the limit is per account and one
    process's backoff must hold for all of them. A hit that lands while a
    cooldown is still active doubles it (exponential backoff), so a
    caller that keeps retrying into a ban spaces itself out instead of
    prolonging it; the asked-for `Retry-After` seconds are always honored
    as a floor. `now` and `sleep` are injectable for tests.
    """

    def __init__(
        self,
        path: str,
        capacity: float = GRAPHQL_CAPACITY,
        refill_per_min: float = GRAPHQL_REFILL_PER_MIN,
        max_wait_s: float = GRAPHQL_MAX_WAIT_S,
        now=time.time,
        sleep=time.sleep,
    ):
        self.path = path
        self.capacity = capacity
        self.refill_per_min = refill_per_min
        self.max_wait_s = max_wait_s
        self.now = now
        self.sleep = sleep

    def acquire(
        self,
        *,
        cost: float = GRAPHQL_CALL_COST,
        resource: str = "graphql",
        priority: str = LOOP_PRIORITY,
    ) -> None:
        """Take `cost` points for `resource`, waiting while the bucket is short.

        Cost and resource are keyword-only: the take this delegates to
        orders its own parameters differently, so a positional second
        argument would bind to the wrong parameter and silently pace
        the wrong bucket. A positional pass fails fast instead.
        """
        waited = 0.0
        while True:
            wait = self._update(
                lambda state, now: self._take(
                    state, now, cost=cost, resource=resource, priority=priority
                )
            )
            if wait <= 0.0:
                return
            if stop_requested():
                raise GhError(
                    "unavailable",
                    f"GraphQL pacing: stop requested while waiting for "
                    f"{cost:g} points; retry later",
                )
            if waited + wait > self.max_wait_s:
                # Only an agent-class wait reads as share starvation:
                # a loop-class wait is genuine bucket emptiness, so it
                # stays a genuine failure instead of collapsing into
                # the starved share.
                suffix = (
                    " (loop share exhausted, shared bucket empty)"
                    if priority == AGENT_PRIORITY
                    else ""
                )
                raise GhError(
                    "unavailable",
                    f"GraphQL pacing: {cost:g} points unavailable for "
                    f"{waited + wait:.0f}s; retry later{suffix}",
                )
            nap = min(wait, _PACING_NAP_S)
            self.sleep(nap)
            waited += nap

    def charge(self, *, cost: float, resource: str = "graphql") -> None:
        """Deduct `cost` without waiting, for a call that goes through anyway.

        A call whose wait exceeded the cap still hit the API, so it must still
        draw on the bucket. The balance may go negative, down to -capacity, so
        the debt stays bounded and later callers wait it off. The debt lands
        on the caller's resource sub-balance (and the legacy shared tally),
        so later callers of the same resource wait it off. Cost and
        resource are keyword-only, like `acquire`: one spelling, so a
        positional second argument cannot bind to the wrong parameter.
        """
        key = _RESOURCE_KEYS.get(resource, "graphql_tokens")
        charged = _CHARGED_KEYS.get(resource, "charged_graphql")

        def take(state, now):
            state["tokens"] = max(-self.capacity, state["tokens"] - cost)
            state[key] = max(-self.capacity, state[key] - cost)
            state[charged] = state.get(charged, 0.0) + cost
            return 0.0

        self._update(take)

    def refund(self, *, cost: float, resource: str = "graphql") -> None:
        """Give back `cost` points, up to a full bucket, after a 304 answer.

        A conditional read acquires its full cost upfront (the bucket
        must hold a whole read before the call goes out) and then pays
        only the not-modified charge, so the difference comes back
        here. Unlike `charge`, the balances never rise past capacity:
        a refund restores headroom, never grants a burst. The
        cumulative charged total drops by the points actually
        restored (less than the refund against an already-full
        bucket, where the cap absorbs it), so the doctor's
        charged-vs-measured split stays the net metered spend. Cost
        and resource are keyword-only, like `acquire` and `charge`:
        one spelling, so a positional cost cannot refund the wrong
        bucket.
        """
        key = _RESOURCE_KEYS.get(resource, "graphql_tokens")
        charged = _CHARGED_KEYS.get(resource, "charged_graphql")

        def take(state, now):
            before = state[key]
            state["tokens"] = min(self.capacity, state["tokens"] + cost)
            state[key] = min(self.capacity, state[key] + cost)
            state[charged] = state.get(charged, 0.0) - (state[key] - before)
            return 0.0

        self._update(take)

    def cooldown(self, seconds: float) -> None:
        seconds = min(seconds, GRAPHQL_MAX_COOLDOWN_S)

        def change(state, now):
            if now < state["cooldown_until"]:
                # Still backed off: double the last window, keeping what
                # the answer asked for as the floor.
                previous = state.get("backoff_s", seconds) or seconds
                seconds_eff = max(seconds, min(previous * 2, GRAPHQL_MAX_COOLDOWN_S))
            else:
                seconds_eff = seconds
            state["backoff_s"] = seconds_eff
            state["cooldown_until"] = max(state["cooldown_until"], now + seconds_eff)
            return 0.0

        self._update(change)

    def note_reported(self, resource: str, remaining: float, reset_epoch: float) -> None:
        """Fold one reported remaining count in, downward only.

        The provider's count is the authority, mapped from its 5000
        points onto bucket units: a balance drops to the mapped count
        when that is lower, and never rises to it (a stale high read
        must not grant a burst). One resource's report never touches
        the other's balance; a zero remaining pushes the shared
        cooldown to the reported reset. `resource` is "core" (REST,
        "rest" accepted) or "graphql".
        """
        key = _RESOURCE_KEYS.get(resource)
        if key is None:
            raise ValueError(f"unknown rate limit resource {resource!r}")
        mapped = min(self.capacity, max(0.0, float(remaining)) * self.capacity / REPORTED_LIMIT)

        def change(state, now):
            if mapped < state[key]:
                state[key] = mapped
            if remaining <= 0:
                state["cooldown_until"] = max(state["cooldown_until"], float(reset_epoch))
            return 0.0

        self._update(change)

    def cooldown_remaining(self) -> float:
        """Seconds of shared cooldown left, 0 when calls may proceed.

        Read-only: it never charges the bucket, so a caller (a snapshot)
        can fail fast without spending an API call into a ban.
        """

        def peek(state, now):
            return max(0.0, state["cooldown_until"] - now)

        return self._update(peek)

    def _take(self, state, now, *, cost, resource="graphql", priority=LOOP_PRIORITY):
        if state["cooldown_until"] > now:
            return state["cooldown_until"] - now
        # Spending is isolated per resource: only the resource's own
        # sub-balance gates, so a REST burst never drains GraphQL
        # headroom (docs/19 section 5). The shared tally still records
        # every spend, but nothing waits on it.
        key = _RESOURCE_KEYS.get(resource, "graphql_tokens")
        if priority != AGENT_PRIORITY and state[key] - cost < LOOP_RESERVE_POINTS:
            # The loop's share is spent: fail fast instead of napping,
            # so the step stops early and the reserved remainder stays
            # for agent and forge-action calls. An agent-class acquire
            # of the same points succeeds below. The message names the
            # shortfall and the refill wait, so the pass summary can
            # say how long the next pass must wait.
            shortfall = cost - (state[key] - LOOP_RESERVE_POINTS)
            refill_s = max(0.0, shortfall) * 60.0 / self.refill_per_min
            raise GhError(
                "unavailable",
                f"loop share exhausted ({cost:g} points would dip into the "
                f"{LOOP_RESERVE_POINTS:g}-point reserve kept for agent calls; "
                f"shortfall {max(0.0, shortfall):g} points, "
                f"refill needs {refill_s:.0f}s); retry next pass",
            )
        short = max(cost - state[key], 0.0)
        if short > 0.0:
            return short * 60.0 / self.refill_per_min
        # The debt stays bounded, like `charge`: debt another resource
        # left (a charge floors the shared tally too) must not let a
        # take here push it below the floor.
        state["tokens"] = max(-self.capacity, state["tokens"] - cost)
        state[key] = max(-self.capacity, state[key] - cost)
        charged = _CHARGED_KEYS.get(resource, "charged_graphql")
        state[charged] = state.get(charged, 0.0) + cost
        return 0.0

    def _update(self, change) -> float:
        from korapy import paths as paths_mod

        try:
            paths_mod.ensure_dir(os.path.dirname(self.path))
            with open(self.path + ".lock", "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    now = self.now()
                    state = self._read(now)
                    elapsed = max(0.0, now - state["updated"])
                    refill = elapsed * self.refill_per_min / 60.0
                    state["tokens"] = min(self.capacity, state["tokens"] + refill)
                    for key in ("core_tokens", "graphql_tokens"):
                        state[key] = min(self.capacity, state[key] + refill)
                    state["updated"] = now
                    wait = change(state, now)
                    self._write(state)
                    return wait
                finally:
                    fcntl.flock(lock, fcntl.LOCK_UN)
        except OSError as err:
            raise GhError("unavailable", f"GraphQL pacing state {self.path}: {err}") from err

    def _read(self, now: float) -> dict:
        try:
            with open(self.path) as handle:
                raw = json.load(handle)
            return {
                "tokens": float(raw["tokens"]),
                "updated": float(raw["updated"]),
                "cooldown_until": float(raw["cooldown_until"]),
                "backoff_s": float(raw.get("backoff_s", 0.0)),
                # New per-resource keys: an old state file lacks them
                # and reads as a full bucket, never as corrupt state.
                "core_tokens": float(raw.get("core_tokens", self.capacity)),
                "graphql_tokens": float(raw.get("graphql_tokens", self.capacity)),
                # Cumulative charged totals: an old state file never
                # metered them and reads as nothing charged yet.
                "charged_core": float(raw.get("charged_core", 0.0)),
                "charged_graphql": float(raw.get("charged_graphql", 0.0)),
            }
        except FileNotFoundError:
            return {
                "tokens": self.capacity,
                "updated": now,
                "cooldown_until": 0.0,
                "backoff_s": 0.0,
                "core_tokens": self.capacity,
                "graphql_tokens": self.capacity,
                "charged_core": 0.0,
                "charged_graphql": 0.0,
            }
        except (OSError, ValueError, KeyError, TypeError):
            # Unreadable state may hide a cooldown another process just wrote,
            # so back off once instead of resuming at a full burst.
            return {
                "tokens": self.capacity,
                "updated": now,
                "cooldown_until": now + GRAPHQL_COOLDOWN_S,
                "backoff_s": GRAPHQL_COOLDOWN_S,
                "core_tokens": self.capacity,
                "graphql_tokens": self.capacity,
                "charged_core": 0.0,
                "charged_graphql": 0.0,
            }

    def _write(self, state: dict) -> None:
        from korapy.paths import atomic_write_text

        atomic_write_text(self.path, json.dumps(state))


def pacing_path() -> str:
    """The machine-wide bucket file: the only resolver for the default path.

    `_pacer` builds the shared bucket on it, and the test tripwire
    compares against it, so the guarded default cannot drift from the
    production one.
    """
    from korapy.paths import state_dir

    return os.path.join(state_dir(), "graphql-pacing.json")


def _pacer() -> GraphqlPacer:
    """The machine-wide pacer, in korapy's state dir, at the configured capacity and refill."""
    return GraphqlPacer(
        pacing_path(),
        capacity=float(bucket_capacity()),
        refill_per_min=refill_per_min(),
    )


def _variable_flags(key: str, value) -> list[str]:
    """One variable as `-f`/`-F` flags, expanding composite values.

    Scalars keep the established rule (`-F` for typed int and bool
    values, `-f` for strings). A list expands to one bracketed flag per
    entry (`key[]=v` for scalars, `key[][sub]=v` for the entries of a
    dict, in order), which is how `gh` groups object lists; a dict
    expands to `key[sub]=v`. An empty list expands to nothing. Deeper
    nesting JSON-encodes the leaf.
    """
    if isinstance(value, dict):
        flags: list[str] = []
        for sub, leaf in value.items():
            flags += _variable_flags(f"{key}[{sub}]", leaf)
        return flags
    if isinstance(value, (list, tuple)):
        flags = []
        for entry in value:
            if isinstance(entry, dict):
                for sub, leaf in entry.items():
                    flags += _variable_flags(f"{key}[][{sub}]", leaf)
            else:
                flags += _variable_flags(f"{key}[]", entry)
        return flags
    if isinstance(value, bool):
        return ["-F", f"{key}={json.dumps(value)}"]
    if isinstance(value, int):
        return ["-F", f"{key}={value}"]
    if isinstance(value, (str, float)) or value is None:
        return ["-f", f"{key}={value}"]
    return ["-f", f"{key}={json.dumps(value)}"]


def graphql_args(query: str, variables: dict) -> list[str]:
    """`gh api graphql` arguments for one query and its variables.

    The one builder for GraphQL arguments: `graphql` sends these, and
    callers that must read the response body themselves (a body that
    carries GraphQL `errors` beside partial `data`, which `graphql`
    refuses to return) build the same arguments for the raw `run` seam.
    """
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        args += _variable_flags(key, value)
    return args


def split_rate_limit_headers(text: str) -> tuple[str, dict[str, str]]:
    """Split a `gh api -i` answer into `(body, headers)`.

    Header names are lower-cased. An answer with no header block (a
    fake runner, a non-`api` call) returns itself with no headers.
    """
    if not text or not text.startswith("HTTP/"):
        return text or "", {}
    cuts = [(text.find(sep), len(sep)) for sep in ("\r\n\r\n", "\n\n")]
    cuts = [(at, size) for at, size in cuts if at >= 0]
    if not cuts:
        return text, {}
    at, size = min(cuts)
    headers: dict[str, str] = {}
    for line in text[:at].splitlines()[1:]:
        name, colon, value = line.partition(":")
        if colon:
            headers[name.strip().lower()] = value.strip()
    return text[at + size :], headers


def _note_run_headers(args: list[str], text: str) -> str:
    """Note one subprocess answer's headers on the shared bucket.

    Returns the body with the header block split off. Best-effort: a
    bucket that cannot be written never breaks a call that already
    answered, so every failure here keeps the body and moves on. The
    injectable `_note_rate_limit_headers` does the parsing, so the
    unknown-resource fallback cannot diverge from the paced callers.
    """
    body, headers = split_rate_limit_headers(text or "")
    if not headers:
        return body
    default = "graphql" if "graphql" in args else "core"
    try:
        return _note_rate_limit_headers(_pacer(), text or "", default)
    except Exception:
        return body


def _note_headers_on(pacer, headers: dict, default_resource: str) -> None:
    """Fold one answer's header mapping into the bucket, downward only.

    The shared core behind both note paths: `gh api -i` text (split
    first) and the stdlib transport's response mapping (lower-cased
    first, since the wire case varies). Only an answer carrying both
    reported headers moves the pacer, and only through
    `note_reported` (downward only). A pacer double with no such
    method (older test fakes) is a no-op. An unknown resource folds
    into the default instead of breaking a call that already answered.
    """
    lowered = {str(key).lower(): value for key, value in dict(headers or {}).items()}
    try:
        remaining = float(lowered["x-ratelimit-remaining"])
        reset = float(lowered["x-ratelimit-reset"])
    except (KeyError, ValueError, TypeError):
        return
    note = getattr(pacer, "note_reported", None)
    if not callable(note):
        return
    resource = lowered.get("x-ratelimit-resource") or default_resource
    try:
        note(resource, remaining, reset)
    except ValueError:
        # An unknown resource never breaks a call that already
        # answered: it folds into the default resource instead.
        if resource != default_resource:
            note(default_resource, remaining, reset)


#: The snapshot bucket each reported resource records into: "core"
#: is the REST word. An answer naming another resource folds into the
#: default resource's bucket, like the pacer fallback above.
_RESOURCE_BUCKETS = {"core": "rest", "rest": "rest", "graphql": "graphql"}


def _record_budget(headers: dict, default_resource: str) -> None:
    """Record one answer's reported numbers in the budget cache file.

    `headers` carries already-lowered names (the `-i` split lowercases,
    and the transport path lowercases before calling). Only numbers are
    stored (remaining, limit, reset per bucket), never tokens or headers,
    and only for the bucket the resource maps to; an answer naming
    another resource folds into the default resource's bucket.
    Best-effort: a cache that cannot be written never breaks the call
    that already answered. Transport values are not guaranteed strings,
    so unusable values read as no reading instead of raising.
    """
    try:
        remaining = float(headers["x-ratelimit-remaining"])
        reset = float(headers["x-ratelimit-reset"])
    except (KeyError, ValueError, TypeError):
        return
    try:
        limit = int(headers["x-ratelimit-limit"])
    except (KeyError, ValueError, TypeError):
        limit = None
    resource = headers.get("x-ratelimit-resource") or default_resource
    bucket = _RESOURCE_BUCKETS.get(resource, _RESOURCE_BUCKETS.get(default_resource))
    if bucket is not None:
        try:
            from korapy.github import budget as _budget

            _budget.record(bucket, int(remaining), limit, reset)
        except Exception:
            pass


def _note_rate_limit_headers(pacer, text: str, default_resource: str) -> str:
    """Note one answer's reported rate limit on `pacer`; return its body.

    Only an answer carrying both reported headers moves the pacer, and
    only through `note_reported` (downward only). The same answer is
    recorded in the budget cache file for the snapshot's `github`
    section: only numbers, best-effort, so a cache that cannot be
    written never breaks the call. A pacer double with no such method
    (older test fakes) simply keeps the body.
    """
    body, headers = split_rate_limit_headers(text or "")
    if not headers:
        return body
    _note_headers_on(pacer, headers, default_resource)
    _record_budget(headers, default_resource)
    return body


def note_transport_headers(headers: dict, default_resource: str, pacer=None) -> None:
    """Fold one transport answer's reported limits into a bucket.

    `headers` is the stdlib transport's response header mapping (any
    case); `default_resource` is "core" for REST and "graphql" for the
    GraphQL read. `pacer` is the bucket the caller meters (tests inject
    a fake); None keeps the shared bucket. Only an answer carrying both
    reported headers moves the pacer, downward only, the way the
    subprocess path does through the `-i` text. The same answer is
    recorded in the budget cache file for the snapshot's `github`
    section, so a host serving only through the transport still reports
    a reading instead of "no reading yet". Best-effort and never
    raising: a bucket that cannot be written never breaks a call that
    already answered. The transport calls this for its paced answers
    (success and failure alike); the subprocess path notes through the
    `-i` text instead, so both selections learn the same signal
    (docs/19, section 5).
    """
    try:
        lowered = {str(key).lower(): value for key, value in dict(headers or {}).items()}
    except Exception:
        return
    try:
        _note_headers_on(pacer if pacer is not None else _pacer(), lowered, default_resource)
    except Exception:
        pass
    try:
        _record_budget(lowered, default_resource)
    except Exception:
        pass


def _include_args(args: list[str]) -> list[str]:
    """`args` with `-i` after `api`, so the seam sees the rate headers."""
    if args and args[0] == "api" and "-i" not in args and "--include" not in args:
        return ["api", "-i", *args[1:]]
    return list(args)


def _log_call(argv, *, caller, shape, exit_code, duration_s, throttled, paced: bool = True) -> None:
    """Append one redacted line for an in-process call to the shared log.

    Best-effort: a log that cannot be written never breaks a call that
    already answered. The log, its redaction and its path live in
    `korapy.github.ghshim`; the import stays local so the shim's own
    top-level `gh` import never cycles. `paced` flags calls the bucket
    already charged upstream; the bypass runner logs with it unset the
    way the shim would have.
    """
    try:
        from korapy.github import ghshim

        ghshim.append_call(
            caller=caller,
            argv=list(argv),
            exit_code=exit_code,
            duration_s=duration_s,
            throttled=throttled,
            paced=paced,
            shape=shape,
        )
    except Exception:
        pass


def _rest_shape(argv) -> str | None:
    """A redacted shape token for a REST call: the redacted short argv joined.

    The words are already redacted (`short_argv` blanks non-plain words),
    so endpoint paths and bodies never reach the log. None when even the
    redacted words are empty.
    """
    try:
        from korapy.github import ghshim

        return " ".join(ghshim.short_argv(argv)) or None
    except Exception:
        return None


def refund_not_modified(pacer, run, *, cost: float, resource: str) -> None:
    """Refund a 304-served read down to the not-modified charge. Best-effort.

    `run` is the seam the paced call just succeeded through: only a
    run that served the answer from its stored body (the transport's
    `last_not_modified` flag, set on a pure 304 serve) earns the
    refund, down to the configured `github.not_modified_cost`. Any
    other run (the subprocess seam, a fake without the flag) keeps
    the full upfront charge. Errors never reach here: a call that
    went out and failed keeps what it acquired. Never raises: a
    refund that cannot be written must not break a call that already
    answered.
    """
    if getattr(run, "last_not_modified", False) is not True:
        return
    try:
        reduced = charge_for("not-modified", cost, not_modified=_default_not_modified_cost())
    except (ValueError, settings.SettingsError):
        return
    if reduced >= cost:
        return
    try:
        pacer.refund(cost=cost - reduced, resource=resource)
    except (GhError, AttributeError, TypeError):
        return


def graphql(
    query: str, run=None, pacer=None, caller="drive", priority: str = LOOP_PRIORITY, **variables
) -> dict:
    """Run a GraphQL query and return its `data` payload, paced by the
    machine-wide bucket. A mutation costs GRAPHQL_MUTATION_COST, a
    read GRAPHQL_CALL_COST; a rate-limit answer starts a shared cooldown.

    `run` and `pacer` are injected for tests and default to the real
    ones: `run(args, paced=True)` runs `gh`, and the pacer meters the
    shared bucket. `caller` names the call-log tag (default `"drive"`).
    `priority` is the bucket class: loop reads stop at the reserve,
    agent and forge-action calls spend it. Their names are reserved
    for these seams and are never sent as variables: every other
    keyword becomes a `-f`/`-F` variable (lists and dicts expand to
    bracketed flags, so option lists ride along), and a query needing
    variables named `run`, `pacer`, `caller` or `priority` cannot go
    through this function as written.
    Every attempt appends one redacted line to the shared call log."""
    active_pacer = _pacer() if pacer is None else pacer
    # The parameter shadows the module's `run`: fall back to it by name,
    # so tests patching the module attribute still steer the default.
    active_run = globals()["run"] if run is None else run
    args = graphql_args(query, variables)
    cost = GRAPHQL_MUTATION_COST if re.search(r"\bmutation\b", query) else GRAPHQL_CALL_COST
    start = time.monotonic()
    active_pacer.acquire(cost=cost, resource="graphql", priority=priority)
    try:
        payload = json.loads(
            _note_rate_limit_headers(active_pacer, active_run(args, paced=True), "graphql")
        )
        refund_not_modified(active_pacer, active_run, cost=cost, resource="graphql")
    except GhError as err:
        _note_rate_limit_headers(active_pacer, err.output, "graphql")
        throttled = is_rate_limited(str(err))
        if throttled:
            active_pacer.cooldown(retry_after_s(str(err)))
        elif is_rate_limited(err.output):
            # The errors body rides on a failed run: `gh api graphql`
            # exits non-zero on any GraphQL `errors` entry, so the
            # rate-limit answer lives in the output, not the message.
            # Normalize it so the reset-wait retry sees every form.
            text = err.output or ""
            active_pacer.cooldown(retry_after_s(text))
            err = GhError("unavailable", text, output=text)
            throttled = True
        _log_call(
            args,
            caller=caller,
            shape=None,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=throttled,
        )
        raise err
    except Exception:
        # A corrupt body still spent the call, so it still logs.
        _log_call(
            args,
            caller=caller,
            shape=None,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
        )
        raise
    if isinstance(payload, dict) and payload.get("errors"):
        errors = payload["errors"]
        text = json.dumps(errors)
        # Structured first: a RATE_LIMITED entry is rate limited even
        # when its message names a repo carrying a marker word.
        types = {entry.get("type") for entry in errors if isinstance(entry, dict)}
        if "RATE_LIMITED" in types or is_rate_limited(text):
            active_pacer.cooldown(retry_after_s(text))
            _log_call(
                args,
                caller=caller,
                shape=None,
                exit_code=1,
                duration_s=time.monotonic() - start,
                throttled=True,
            )
            raise GhError("unavailable", text)
        _log_call(
            args,
            caller=caller,
            shape=None,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
        )
        raise GhError("other", text)
    if not isinstance(payload, dict) or "data" not in payload:
        # A valid-JSON body with neither `data` nor `errors` is a
        # failure, and it must log as one instead of crashing after
        # a success line.
        _log_call(
            args,
            caller=caller,
            shape=None,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
        )
        raise GhError("other", json.dumps(payload))
    _log_call(
        args,
        caller=caller,
        shape=None,
        exit_code=0,
        duration_s=time.monotonic() - start,
        throttled=False,
    )
    return payload["data"]


def paced_run(
    args: list[str],
    cost: float = REST_READ_COST,
    timeout: float | None = GH_TIMEOUT_S,
    run=None,
    pacer=None,
    caller="drive",
    priority: str = LOOP_PRIORITY,
) -> str:
    """Run a REST `gh` call through the shared bucket.

    `run` charges nothing, so unpaced REST bursts (launch title reads, list
    probes) all draw on the same per-account secondary budget the bucket
    meters. Pass REST_WRITE_COST for mutative calls. A rate-limit answer
    starts the shared cooldown, like `graphql` does.

    `run` and `pacer` are injected for tests and default to the real
    ones, the same way the REST adapter takes `run`. `caller` names the
    call-log tag (default `"drive"`); `priority` is the bucket class
    (loop reads stop at the reserve, agent and forge-action calls spend
    it). Every attempt appends one redacted line to the shared call log.
    """
    active_pacer = _pacer() if pacer is None else pacer
    # The parameter shadows the module's `run`: fall back to it by name,
    # so tests patching the module attribute still steer the default.
    active_run = globals()["run"] if run is None else run
    start = time.monotonic()
    active_pacer.acquire(cost=cost, resource="core", priority=priority)
    shape = _rest_shape(args)
    try:
        out = _note_rate_limit_headers(
            active_pacer, active_run(args, timeout=timeout, paced=True), "core"
        )
        refund_not_modified(active_pacer, active_run, cost=cost, resource="core")
    except GhError as err:
        _note_rate_limit_headers(active_pacer, err.output, "core")
        throttled = is_rate_limited(str(err))
        if throttled:
            active_pacer.cooldown(retry_after_s(str(err)))
        _log_call(
            args,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=throttled,
        )
        raise
    except Exception:
        # A failing seam still spent the call, so it still logs.
        _log_call(
            args,
            caller=caller,
            shape=shape,
            exit_code=1,
            duration_s=time.monotonic() - start,
            throttled=False,
        )
        raise
    _log_call(
        args,
        caller=caller,
        shape=shape,
        exit_code=0,
        duration_s=time.monotonic() - start,
        throttled=False,
    )
    return out


class _ResetWaitPacer:
    """One pacer as the reset-wait retry sees it: no guessed cooldown.

    `paced_run` sets the shared cooldown from the seconds a rate-limit
    message happens to name; a retry-managed caller instead waits for
    the reported reset, which is the authority, and a long guess must
    not make its retried `acquire` die on the pacing cap before the
    reset arrives. Every other pacer duty delegates unchanged, so the
    bucket still charges and still learns reported counts. Callers on
    plain `paced_run` keep setting the shared cooldown as before.
    """

    def __init__(self, pacer):
        self._pacer = pacer

    def acquire(self, *args, **kwargs):
        return self._pacer.acquire(*args, **kwargs)

    def charge(self, *args, **kwargs):
        return self._pacer.charge(*args, **kwargs)

    def refund(self, *args, **kwargs):
        return self._pacer.refund(*args, **kwargs)

    def cooldown(self, seconds):
        return None

    def note_reported(self, *args, **kwargs):
        note = getattr(self._pacer, "note_reported", None)
        if callable(note):
            return note(*args, **kwargs)
        return None


#: The retry bound for paced calls without an explicit `budget_s`,
#: resolved once per process: every paced call otherwise pays a live
#: settings load. Callers that already hold a `Resolved` (merge) keep
#: threading their own `budget_s` instead. Tests reset the cache
#: through `reset_default_budget_s`.
_process_budget_s: int | None = None


def _default_budget_s() -> int:
    """The retry bound when the caller threads none: resolved once."""
    global _process_budget_s
    if _process_budget_s is None:
        from korapy.github.retry import retry_max_wait_s

        _process_budget_s = retry_max_wait_s()
    return _process_budget_s


def reset_default_budget_s() -> None:
    """Forget the cached retry bound (tests only)."""
    global _process_budget_s
    _process_budget_s = None


def paced_run_with_reset_wait(
    args: list[str],
    cost: float = REST_READ_COST,
    timeout: float | None = GH_TIMEOUT_S,
    run=None,
    pacer=None,
    budget_s: float | None = None,
    now=None,
    sleep=None,
    stop=None,
    caller="drive",
    priority: str = LOOP_PRIORITY,
) -> str:
    """`paced_run` under the reset-wait retry (docs/19, section 1).

    Every retried call runs the full `paced_run`, so its pacer nap
    counts against the same wall-clock bound the retry measures. This
    is the runner the forge and tracker adapters are wired with in
    production, so an in-process caller waits the way a script would.
    `budget_s` defaults to the bound resolved once per process;
    `caller` names the call-log tag (default `"drive"`);
    `priority` is the bucket class (loop reads stop at the reserve,
    agent and forge-action calls spend it). A loop-share stop is not
    a rate-limit answer, so the retry re-raises it at once instead of
    sleeping out a reset. A caller-supplied `stop` governs the reset
    naps only; naps inside the retried paced calls still consult the
    global seam flag. Tests inject a fake clock, sleep, and stop.
    """
    from korapy.github.retry import run_with_reset_wait

    active_pacer = _ResetWaitPacer(_pacer() if pacer is None else pacer)
    return run_with_reset_wait(
        lambda call_args: paced_run(
            call_args,
            cost=cost,
            timeout=timeout,
            run=run,
            pacer=active_pacer,
            caller=caller,
            priority=priority,
        ),
        list(args),
        budget_s=_default_budget_s() if budget_s is None else budget_s,
        now=time.time if now is None else now,
        sleep=time.sleep if sleep is None else sleep,
        stop=stop,
    )


def graphql_with_reset_wait(
    query: str,
    run=None,
    pacer=None,
    budget_s: float | None = None,
    now=None,
    sleep=None,
    stop=None,
    caller="drive",
    priority: str = LOOP_PRIORITY,
    **variables,
) -> dict:
    """`graphql` under the reset-wait retry (docs/19, section 1).

    Every retried call runs the full `graphql`, so its pacer nap
    counts against the same wall-clock bound the retry measures. This
    is the runner the forge merge gate and the board adapters are wired
    with, so an in-process caller waits the way a script would.
    `budget_s` defaults to the bound resolved once per process;
    `caller` names the call-log tag (default `"drive"`), shared by
    every retried line including the reset read; `priority` is the
    bucket class (loop reads stop at the reserve, agent and
    forge-action calls spend it), threaded through the GraphQL read
    and the reset read alike; a caller-supplied `stop` governs the
    reset naps only, while naps inside the retried paced calls still
    consult the global seam flag; tests inject a fake clock, sleep,
    and stop. Like `paced_run_with_reset_wait`, the guessed cooldown never
    lands while a retry manages the call: the reported reset is the
    authority, while the bucket still charges and still learns reported
    counts. `caller` and `priority` are reserved for the seams and are
    never sent as variables, the way `graphql` reserves `run`,
    `pacer`, `caller` and `priority`.
    """
    from korapy.github.retry import run_with_reset_wait

    inner_pacer = _ResetWaitPacer(_pacer() if pacer is None else pacer)
    raw = globals()["run"] if run is None else run
    args = graphql_args(query, variables)

    def attempt(call_args):
        if list(call_args) == ["api", "rate_limit"]:
            return paced_run(
                list(call_args), run=raw, pacer=inner_pacer, caller=caller, priority=priority
            )
        return graphql(
            query, run=raw, pacer=inner_pacer, caller=caller, priority=priority, **variables
        )

    # The reset read answers `str` for the helper; the GraphQL attempt
    # answers the `data` dict, which is what the caller gets back. The
    # helper's declared return is the reset read's `str`, so the answer
    # is narrowed at runtime instead of cast (a `str` to `dict` cast is
    # disjoint): only the attempt's answer ever reaches the caller.
    out = run_with_reset_wait(
        attempt,
        args,
        budget_s=_default_budget_s() if budget_s is None else budget_s,
        now=time.time if now is None else now,
        sleep=time.sleep if sleep is None else sleep,
        stop=stop,
    )
    if not isinstance(out, dict):
        raise GhError("other", f"unusable graphql answer: {out!r}")
    return out


def pacer_cooldown_remaining() -> float:
    """Seconds of shared GraphQL cooldown left, 0 when calls may proceed.

    Never raises: only a lock/makedirs failure reads as no cooldown, so a
    fail-fast check cannot break callers that would otherwise proceed. A
    corrupt state file fails closed through the pacer's one-cooldown
    fallback, like any other paced call.
    """
    try:
        return _pacer().cooldown_remaining()
    except GhError:
        return 0.0


def default_branch(owner: str, repo: str, gh_run=None) -> str:
    """Default branch of ``owner/repo`` from the REST repo object.

    The REST field is ``default_branch`` (snake case). ``""`` when the
    answer is empty; a failed read raises, and the caller picks the
    fallback. The default-branch gate is the only caller: one
    repo-object read per repository per pass, and the pass reads each
    repository once, so no cache is kept.
    """
    key = f"{owner}/{repo}"
    out = (gh_run or run)(["api", f"repos/{key}", "--jq", ".default_branch"])
    return (out or "").strip()


def normalize_pr_body(body: str) -> str:
    """Replace literal ``\\n`` escapes with real newlines.

    oh-my-pi serializes PR bodies with escaped newlines that GitHub then
    renders literally (``\\n`` visible in the body). This heals a body that
    already contains those escapes while leaving correctly formed bodies
    untouched. Handles ``\\r\\n`` first so a Windows-escaped sequence does
    not become ``\\r`` plus newline.
    """
    if not body or "\\n" not in body and "\\r" not in body:
        return body
    # \\r\\n -> newline first, then remaining \\n / \\r
    return body.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")


def contains_literal_escapes(body: str) -> bool:
    """Whether body contains literal ``\\n`` / ``\\r`` escapes instead of newlines.

    Code fences and inline code spans are stripped before checking
    so documenting the bug (e.g. ``--body "a\\nb"``) does not trip
    the gate. Reads through `prose.body_text_outside_code` (one
    fact, one place), the same reader takeoff scans, so both agree
    on what counts as outside code.
    """
    if not body:
        return False
    visible = prose.body_text_outside_code(body)
    return "\\n" in visible or "\\r" in visible


#: The neutral home for fence-aware scans (`korapy.prose`): this alias
#: keeps existing import sites working while the one fact lives there.
split_outside_fences = prose.split_outside_fences


def extract_review_section(body: str) -> str | None:
    """Return the text under the `## Review` heading, or None when absent.

    The heading match is case-insensitive and accepts levels 1-6, so
    `## Review` and `### review` both count. Headings inside fenced code
    blocks are ignored, so quoting the template does not fake a record.
    The section runs to the next heading outside a fence, or end of body.
    It is the review-gate record a merge gate requires; takeoff and any
    merge gate share this parser so both agree on what counts.
    """
    import re as _re

    if not body:
        return None
    rows = split_outside_fences(body)
    start = None
    for i, (line, outside) in enumerate(rows):
        if outside and _re.match(r"#{1,6}\s+review\s*$", line, _re.IGNORECASE):
            start = i
            break
    if start is None:
        return None
    collected = []
    for line, outside in rows[start + 1 :]:
        if outside and _re.match(r"#{1,6}\s+\S", line):
            break
        collected.append(line)
    return "\n".join(collected)


def has_review_record(body: str) -> bool:
    """Whether body carries a non-empty review-gate record.

    Present-but-blank (whitespace only) does not count: `"No findings"`
    is the valid empty record. Shared by takeoff's advisory pr-body check
    and any merge gate.
    """
    section = extract_review_section(body)
    return section is not None and section.strip() != ""


def has_readme_na_note(body: str) -> bool:
    """Whether body excuses a missing README update with a ``README: n/a`` note.

    The takeoff ``check_readme`` advisory warns when the diff touches
    user-visible surface without touching ``README.md``; a ``README: n/a``
    line (case-insensitive, ``na`` without the slash accepted) records the
    developing agent's judgment that no README change is needed, the same
    way ``## Review`` records the review. Notes inside fenced code blocks
    do not count, so quoting the convention does not excuse the diff.
    """
    import re as _re

    if not body:
        return False
    text = "\n".join(line for line, outside in split_outside_fences(body) if outside)
    return _re.search(r"readme\s*:\s*n/?a\b", text, _re.IGNORECASE) is not None


def closing_issue_numbers(pr: dict) -> list[int]:
    """Issue numbers from ``closingIssuesReferences``.

    This is what GitHub populates from close keywords (``Closes #N``),
    and what a coordinator reads to link tickets, so
    takeoff warns off this field rather than regexing the body: a bare
    ``#N`` mention or a ``(#N)`` title suffix does not close anything.
    Tolerates the field missing or null (no references yet) and skips
    entries without an integer number.
    """
    refs = (pr or {}).get("closingIssuesReferences")
    if refs is None:
        refs = (pr or {}).get("closingIssuesRefs") or []
    numbers: list[int] = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        number = ref.get("number")
        if isinstance(number, bool):
            continue
        if isinstance(number, int):
            pass
        elif isinstance(number, str) and number.isdigit():
            number = int(number)
        else:
            continue
        if number not in numbers:
            numbers.append(number)
    return numbers


_REPO_TOKEN = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_REF_TOKEN = r"(?:%s#\d+|#\d+)" % _REPO_TOKEN
_REF_LIST = r"(?:%s(?:[ \t]*(?:,|and|&)?[ \t]*%s)*)" % (_REF_TOKEN, _REF_TOKEN)


#: The neutral home for body prose (`korapy.prose`): this alias keeps
#: existing import sites working while the one fact lives there.
body_text_outside_code = prose.body_text_outside_code


#: The pre-public name, kept working for the callers inside this module.
_body_text_outside_code = body_text_outside_code


def _parse_ref_segment(segment: str, default_repo: str | None) -> list[tuple[str | None, int]]:
    """(repo, number) pairs from one keyword's ref list segment.

    Bare ``#N`` resolves to ``default_repo`` (None when the caller knows
    no repo); ``owner/repo#N`` keeps its qualifier. Order-preserving,
    deduplicated.
    """
    import re as _re

    pairs: list[tuple[str | None, int]] = []
    for match in _re.finditer(r"(%s)?#(\d+)" % _REPO_TOKEN, segment):
        repo = match.group(1)
        if repo is None:
            repo = default_repo
        number = int(match.group(2))
        if (repo, number) not in pairs:
            pairs.append((repo, number))
    return pairs


def refs_issue_numbers(body: str) -> list[int]:
    """Issue numbers a PR body names with ``Refs #N``.

    A partial win lands with ``Refs #N`` rather than
    ``Closes #N``: GitHub does not close the issue on merge, so the
    coordinator links it through this parser instead of
    ``closingIssuesReferences``. Only ``#N`` tokens outside fenced code
    count, so quoting the convention does not link a ticket. Accepts a
    list after one keyword (``Refs #12, #13 and #14``), case-insensitive.
    Same-repo bare refs only; cross-repo ``owner/repo#N`` links parse
    via ``refs_issue_refs``.
    """
    return [n for (_repo, n) in refs_issue_refs(body) if _repo is None]


def refs_issue_refs(body: str, default_repo: str | None = None) -> list[tuple[str | None, int]]:
    """(repo, number) pairs a PR body names with ``Refs``.

    Accepts bare ``#N`` (resolves to ``default_repo``) and cross-repo
    ``owner/repo#N`` in the list after one keyword
    (``Refs #12, owner/repo#13 and #14``), case-insensitive. Only tokens
    outside fenced code and inline code spans count. ``default_repo``
    is the PR's own ``owner/repo``; None leaves bare refs unqualified.
    """
    import re as _re

    if not body:
        return []
    text = _body_text_outside_code(body)
    pairs: list[tuple[str | None, int]] = []
    keyword = _re.compile(r"\brefs\b:?[ \t]*(" + _REF_LIST + r")", _re.IGNORECASE)
    for match in keyword.finditer(text):
        for pair in _parse_ref_segment(match.group(1), default_repo):
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def closes_issue_refs_from_body(
    body: str, default_repo: str | None = None
) -> list[tuple[str | None, int]]:
    """(repo, number) pairs a PR body names with a close keyword.

    Same keyword set as ``closes_issue_numbers_from_body`` (``Closes``,
    ``Fixes``, ...) plus cross-repo ``owner/repo#N`` in the list after
    one keyword (``Closes #12, owner/repo#13``), case-insensitive.
    Bare ``#N`` resolves to ``default_repo``; None leaves it unqualified.
    Only tokens outside fenced code and inline code spans count.
    """
    import re as _re

    if not body:
        return []
    text = _body_text_outside_code(body)
    pairs: list[tuple[str | None, int]] = []
    keyword = _re.compile(
        r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?[ \t]*(" + _REF_LIST + r")", _re.IGNORECASE
    )
    for match in keyword.finditer(text):
        for pair in _parse_ref_segment(match.group(1), default_repo):
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def closes_issue_numbers_from_body(body: str) -> list[int]:
    """Issue numbers a PR body names with a close keyword.

    The CI gate (``.github/workflows/pr-body.yml``) sees only the event
    payload, not ``closingIssuesReferences``, so it parses the body's
    close keywords (``Closes #N``, ``Fixes #N``, ...) the way GitHub
    does. Only ``#N`` tokens outside fenced code count, so quoting the
    convention does not link a ticket. Accepts a list after one keyword
    (``Closes #12, #13 and #14``), case-insensitive.
    """
    import re as _re

    if not body:
        return []
    text = body_text_outside_code(body)
    numbers: list[int] = []
    keyword = _re.compile(
        r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?[ \t]*"
        r"((?:#\d+(?:[ \t]*(?:,|and|&)?[ \t]*))*#\d+)",
        _re.IGNORECASE,
    )
    for match in keyword.finditer(text):
        for token in _re.findall(r"#(\d+)", match.group(1)):
            number = int(token)
            if number not in numbers:
                numbers.append(number)
    return numbers


def body_linked_issue_numbers(body: str) -> list[int]:
    """Ticket numbers a PR body links: closes first, then refs.

    The CI gate's view of ``takeoff.check_pr_body``'s linked set when only
    the body text is available: close-keyword numbers plus ``Refs #N``
    numbers not already listed. An empty result stays advisory, matching
    the local gate.
    """
    numbers = closes_issue_numbers_from_body(body)
    return numbers + [n for n in refs_issue_numbers(body) if n not in numbers]


def body_linked_issue_refs(
    body: str, default_repo: str | None = None
) -> list[tuple[str | None, int]]:
    """Ticket pairs a PR body links: closes first, then refs.

    Repo-qualified view of ``body_linked_issue_numbers``: close-keyword
    pairs plus ``Refs`` pairs not already listed, deduplicated. Bare
    ``#N`` resolves to ``default_repo``; None leaves it unqualified.
    """
    pairs = closes_issue_refs_from_body(body, default_repo)
    return pairs + [p for p in refs_issue_refs(body, default_repo) if p not in pairs]


#: Lines of an issue body that declare dependencies: any line
#: containing "depends on", case-insensitive.
_DEPENDS_LINE_RE = re.compile(r"^.*\bdepends on\b.*$", re.IGNORECASE | re.MULTILINE)

#: A dependency ref on a `Depends on` line: a bare `#N` or a qualified
#: `repo#N` / `owner/repo#N`, as written. Over-qualified shapes such as
#: `a/b/c#N` ride through as written too, so the gate fails closed on
#: them as another repository instead of starting the ticket. The
#: lookbehind keeps the tail of a word from reading as a ref; a
#: qualified match consumes its qualifier, so its `#N` tail never
#: double-counts as a bare ref.
_DEPENDS_REF_RE = re.compile(r"(?<![\w/])([\w.-]+(?:/[\w.-]+)*#\d+|#\d+)\b")


def depends_on(body: str | None) -> tuple[str, ...]:
    """Refs named on `Depends on` lines, first-seen order. Pure.

    Only lines containing "depends on" (case-insensitive) contribute:
    bare `#N` refs plus qualified `repo#N` and `owner/repo#N` refs,
    each as written. A qualified ref stays qualified so the gate fails
    closed on another repository; an over-qualified ref such as
    `a/b/c#N` stays as written too, so it blocks the same way instead
    of reading as no dependency. `depends_blocked_by` resolves the
    bare ones against the tracker's own repo. Duplicates collapse to
    their first appearance; a missing or empty body reads as no
    dependencies.
    """
    found = [
        match
        for line in _DEPENDS_LINE_RE.findall(body or "")
        for match in _DEPENDS_REF_RE.findall(line)
    ]
    return tuple(dict.fromkeys(found))


def depends_blocked_by(repo: str, body: str | None) -> list[str]:
    """`Depends on` refs as blocked-by entries. Pure.

    The one qualifier both tracker modes share: bare `#N` refs from
    `depends_on` resolve against the tracker's own repo, so the gate
    reads them in the same `owner/repo#N` shape the board column uses.
    Qualified refs ride through as written, and the gate fails closed
    on any naming another repository.
    """
    return [ref if not ref.startswith("#") else f"{repo}#{ref[1:]}" for ref in depends_on(body)]


def is_merged_pull(payload) -> bool:
    """Whether a pull-request payload reports a merged pull.

    The one reader of GitHub's merged encoding (an explicit ``merged``
    flag or a ``merged_at`` timestamp) every adapter shares, so the
    tracker and the forge never disagree on what merged means.
    Anything but an object reads as unmerged, never as merged.
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("merged") is True:
        return True
    return bool(payload.get("merged_at"))


def closing_issue_refs(pr: dict, default_repo: str | None = None) -> list[tuple[str | None, int]]:
    """(repo, number) pairs from ``closingIssuesReferences``.

    Repo-qualified view of ``closing_issue_numbers``: each entry keeps
    its ``repository`` (``nameWithOwner``, or ``name`` plus
    ``owner.login``); entries without repo info resolve to
    ``default_repo``. Skips entries without an integer number.
    """
    refs = (pr or {}).get("closingIssuesReferences")
    if refs is None:
        refs = (pr or {}).get("closingIssuesRefs") or []
    pairs: list[tuple[str | None, int]] = []
    for ref in refs or []:
        if not isinstance(ref, dict):
            continue
        number = ref.get("number")
        if isinstance(number, bool):
            continue
        if isinstance(number, int):
            pass
        elif isinstance(number, str) and number.isdigit():
            number = int(number)
        else:
            continue
        repo = default_repo
        child = ref.get("repository")
        if isinstance(child, dict):
            full = child.get("nameWithOwner")
            if isinstance(full, str) and full:
                repo = full
            else:
                name = child.get("name")
                owner = (child.get("owner") or {}).get("login", "")
                if isinstance(name, str) and name and owner:
                    repo = f"{owner}/{name}"
        if (repo, number) not in pairs:
            pairs.append((repo, number))
    return pairs


def linked_issue_refs(pr: dict) -> list[tuple[str, int]]:
    """Ticket pairs a PR links: ``closes`` first, then ``refs``.

    ``closes`` is what GitHub closes on merge; ``refs`` is a partial win that
    leaves the ticket open. Both count as links to the board, so merge gates
    and status derivation share this list.
    """
    linked: list[tuple[str, int]] = []
    for full, number in list(pr.get("closes") or []) + list(pr.get("refs") or []):
        if (full, number) not in linked:
            linked.append((full, number))
    return linked


def branch_issue_number(branch: str | None) -> int | None:
    """Ticket number from a ``<type>/<n>-<slug>`` branch, else None.

    Matches the branch convention in docs/01-design.md (e.g.
    ``feat/119-closes-warning`` yields 119). Branches that do not follow
    it (``master``, ``fix/tests-diskwatch-stop-flake-113``) yield None,
    so the caller falls back to the generic empty-closing-refs warning.
    """
    import re as _re

    if not branch:
        return None
    match = _re.match(r"[^/\s]+/(\d+)(?:-|$)", branch.strip())
    if not match:
        return None
    return int(match.group(1))


def branch_ticket_linked(
    expected: int | None,
    pairs: list[tuple[str | None, int]],
    default_repo: str | None = None,
    siblings: frozenset[str] | set[str] = frozenset(),
) -> bool:
    """True when a linked set satisfies the branch ticket ``expected``.

    The branch's own ticket counts as linked when some pair carries its
    number and is one of: an unqualified ``#N``, the PR's own repo
    (``default_repo``), or a sibling: one of the ``owner/name`` repos
    the same ops root drives, where tickets may live apart from the
    code (``Refs acme/app-ops#450`` on ``fix/450-...`` in ``acme/app``).
    Names match case-insensitively, as GitHub treats them.

    Residual risk, accepted by design: a branch number is not repo
    qualified, so an unrelated same-number ticket in a sibling also
    passes. Any repo outside the PR's own and its siblings, a different
    number, or no ``default_repo`` for a qualified pair, still fails.
    Pure: no I/O.
    """
    if expected is None:
        return False
    allowed = {s.lower() for s in siblings}
    if default_repo:
        allowed.add(default_repo.lower())
    for repo, number in pairs:
        if number != expected:
            continue
        if repo is None:
            return True
        if default_repo and repo.lower() in allowed:
            return True
    return False


def latest_checks(rollup) -> list:
    """The newest ``statusCheckRollup`` entry per check, in rollup order.

    A re-run or a reopen leaves the superseded run on the head commit
    beside the new one, and the newer one is the
    check's state. Check runs key on (workflowName, name), commit
    statuses on their context, and the two shapes never share a key.
    The newest by ``startedAt`` wins, so a newer run in progress reads
    pending; a run still queued carries GitHub's zero time and stays
    behind the older one until it starts, which errs towards red.
    Entries without a ``startedAt`` are all kept: their order is
    unknown.
    """
    entries = [c for c in rollup or [] if isinstance(c, dict)]
    newest = {}
    undated = set()
    for index, check in enumerate(entries):
        started = check.get("startedAt")
        if not isinstance(started, str) or not started:
            undated.add(index)
            continue
        if check.get("context") and not (check.get("name") or check.get("workflowName")):
            key = ("status", "", check["context"])
        else:
            key = ("run", check.get("workflowName") or "", check.get("name") or "")
        if key not in newest or started >= entries[newest[key]]["startedAt"]:
            newest[key] = index
    keep = undated | set(newest.values())
    return [check for index, check in enumerate(entries) if index in keep]
