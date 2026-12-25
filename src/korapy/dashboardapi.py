"""The dashboard API outage watch: one probe, one state file, one alert.

The loop probes the loopback health route every pass and prints one
line naming the API state; past `drive.dashboard_api_alert_after_s`
seconds down it prints one `ALERT` line (and one recovery line), so
the coordinator's log watcher sees a dead consumer-facing service
within one pass. The doctor reads the same probe through its own
view. Reporting only: no restart, no GitHub call, no network beyond
the loopback probe.

Pure core (`is_installed`, `update`, `render_*`,
`resolve_alert_after_s`) over plain data; the probe, the unit query
and the state file go through thin injected seams.
"""

import http.client
import json as json_mod
import os
import subprocess

from korapy import cmdtext, paths, serve, settings


def _positive_int(raw, name):
    """One configured positive integer for the settings layer. Pure."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ValueError(f"{name} must be a positive integer, not {raw!r}")
    return raw


settings.register(
    "drive.dashboard_api_alert_after_s",
    int,
    300,
    "seconds the dashboard API may stay down before the loop prints "
    "one ALERT line (and one recovery line when it answers again)",
    check=lambda raw: _positive_int(raw, "drive.dashboard_api_alert_after_s"),
)

#: The default seconds of API downtime before the loop alerts: one
#: resolver (`resolve_alert_after_s`) reads it, so the pass and the
#: docs never hand-copy the value.
DEFAULT_ALERT_AFTER_S = settings.REGISTRY["drive.dashboard_api_alert_after_s"].default

#: Seconds the loop waits for the local health read: the serve bound,
#: re-exported so the pass resolves it through this module alone.
READ_TIMEOUT_S = serve.SERVE_READ_TIMEOUT_S


def resolve_alert_after_s(raw):
    """The effective alert window in seconds: the default for None. Pure."""
    if raw is None:
        return DEFAULT_ALERT_AFTER_S
    return _positive_int(raw, "drive.dashboard_api_alert_after_s")


def format_addr(host, port):
    """`host:port` for a probed address, bracketed for IPv6. Pure, total."""
    text = str(host or "")
    if ":" in text and not text.startswith("["):
        text = f"[{text}]"
    return f"{text}:{port}"


def format_span(seconds):
    """`seconds` as a short span: "45s", "6m", "2h", "3d". Pure."""
    try:
        secs = max(0, int(seconds))
    except (TypeError, ValueError):
        return "unknown"
    if secs < 60:
        return f"{secs}s"
    mins = secs // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    if hours < 48:
        return f"{hours}h"
    return f"{hours // 24}d"


def probe_health(addr, timeout_s, fetch=None):
    """The local `/v1/health` document from the loopback API.

    `addr` is `(host, port)`; `fetch` (taking the same arguments)
    injects the read in tests. Raises `OSError` when no server
    listens (or the read times out) and `ValueError` when the route
    answers wrongly, so callers map silence to down and a wrong
    answer to down too, never a traceback.
    """
    if fetch is not None:
        return fetch(addr, timeout_s)
    host, port = addr
    # The raw host goes on the wire: brackets are display-only (see
    # `format_addr`), since the resolver rejects a bracketed literal.
    conn = http.client.HTTPConnection(str(host), int(port), timeout=timeout_s)
    try:
        conn.request("GET", "/v1/health", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        status, raw = resp.status, resp.read(65536)
    finally:
        conn.close()
    if status != 200:
        raise ValueError(f"dashboard api health answered HTTP {status}")
    try:
        payload = json_mod.loads(raw.decode("utf-8"))
    except ValueError as err:
        raise ValueError(f"dashboard api health is not JSON: {err}") from err
    if not isinstance(payload, dict):
        raise ValueError("dashboard api health is not a JSON object")
    return payload


def unit_state_for(run):
    """The dashboard API unit state through the systemd seam. Total.

    `run(argv)` is the injected subprocess seam (the doctor's `run`).
    Reads "active (running)" for a live unit, "not installed" when
    the manager knows no such unit, and "unreachable: ..." when the
    manager cannot be asked, never a traceback.
    """
    argv = [
        "systemctl",
        "--user",
        "show",
        "--property=LoadState,ActiveState,SubState",
        "--",
        serve.SERVE_UNIT_NAME,
    ]
    try:
        proc = run(argv)
    except (OSError, subprocess.SubprocessError) as err:
        return f"unreachable: {cmdtext.error_text(err)}"
    if getattr(proc, "returncode", 1) != 0:
        detail = (getattr(proc, "stderr", "") or "").strip()
        return f"unreachable: {serve.SERVE_UNIT_NAME} cannot be read{(': ' + detail) if detail else ''}"
    facts = {}
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            facts[key.strip()] = value.strip()
    if facts.get("LoadState", "not-found") == "not-found":
        return "not installed"
    active, sub = facts.get("ActiveState", "unknown"), facts.get("SubState", "unknown")
    return f"{active} ({sub})"


def production_run(argv):
    """The real systemd seam. Only production calls this; tests inject."""
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=30)


def has_client_copy(env=None):
    """Whether a dashboard client saved a snapshot copy on this host.

    True when the TUI saved-copy dir holds at least one
    `snapshot-*.json` file (both dashboard clients read through the
    same saved copies). A missing dir reads False; an unreadable one
    reads True, failing closed toward probing so an unreadable cache
    never hides an outage.
    """
    try:
        target = paths.tui_saved_copy_dir(env)
    except paths.PathError:
        return False
    try:
        names = os.listdir(target)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return any(
        name.startswith(paths.TUI_SAVED_COPY_PREFIX) and name.endswith(".json") for name in names
    )


def is_installed(unit_state, has_client):
    """Whether the API needs probing: a unit or a client copy. Pure.

    A known unit (anything but "not installed") counts even when dead:
    a dead unit is exactly what the probe must report. An unreachable
    manager (or an unknown reading) proves nothing either way, so the
    loopback port is probed anyway: the read is harmless and
    read-only, and a refused probe then reads down instead of
    reporting a green "not installed" row while silently clearing a
    genuine outage clock. Only a manager that positively knows no
    unit reads not-installed.
    """
    if has_client:
        return True
    if not isinstance(unit_state, str):
        return False
    return unit_state != "not installed"


def production_installed(run=None, env=None):
    """Whether this host needs the API probe. Only production calls this."""
    return is_installed(
        unit_state_for(run if run is not None else production_run),
        has_client_copy(env),
    )


def update(state, *, status, at, alert_after_s):
    """The `(new_state, event)` after one probe: the outage step. Pure.

    `status` is "up", "down" or "not-installed"; `at` the probe time;
    `alert_after_s` the resolved window. A fresh down opens quietly;
    a down older than the window alerts once per outage; up after an
    alerted outage recovers, up otherwise stays quiet; not-installed
    clears silently. A malformed state reads fresh, never a traceback.
    `event` is None, "alert" or "recovered".
    """
    if status == "not-installed":
        return (None, None)
    down_since = None
    alerted = False
    if isinstance(state, dict):
        since = state.get("down_since")
        if (
            not isinstance(since, bool)
            and isinstance(since, (int, float))
            and isinstance(state.get("alerted"), bool)
        ):
            down_since, alerted = since, state["alerted"]
    if status != "down":
        if down_since is not None and alerted:
            return (None, "recovered")
        return (None, None)
    if down_since is None:
        return ({"down_since": at, "alerted": False}, None)
    down_for = at - down_since
    try:
        down_for = max(0, down_for)
    except TypeError:
        down_for = 0
    if down_for > alert_after_s and not alerted:
        return ({"down_since": down_since, "alerted": True}, "alert")
    return ({"down_since": down_since, "alerted": alerted}, None)


def render_state_line(status, detail="", down_s=None):
    """One pass line naming the API state. Pure."""
    if status == "up":
        return f"korapy drive: dashboard api ok ({detail})"
    if status == "down":
        return f"korapy drive: dashboard api down for {format_span(down_s)} ({detail})"
    return "korapy drive: dashboard api not installed"


def render_alert(detail, down_s):
    """The once-per-outage ALERT line the log watcher greps. Pure."""
    return (
        f"korapy drive: ALERT dashboard api down for {format_span(down_s)} "
        f"({detail}): check that `korapy serve` is running"
    )


def render_recovery(down_s):
    """The recovery line closing an alerted outage. Pure."""
    return f"korapy drive: dashboard api recovered after {format_span(down_s)} down"


class DashboardApiError(Exception):
    """The loop's dashboard API state is unreadable or corrupt."""


def load_state(path):
    """The recorded outage, None when up or never down. Pure read.

    Raises `DashboardApiError` with the exact message the pass warns
    on when the state is unreadable or corrupt.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except FileNotFoundError:
        return None
    except OSError as err:
        raise DashboardApiError(f"dashboard api state {path} is unreadable: {err}") from err
    if not text.strip():
        return None
    try:
        state = json_mod.loads(text)
    except ValueError:
        raise DashboardApiError(f"dashboard api state {path} is corrupt") from None
    if not isinstance(state, dict):
        raise DashboardApiError(f"dashboard api state {path} is corrupt") from None
    return state


def save_state(path, state) -> None:
    """Record the outage, atomically."""
    directory = os.path.dirname(path)
    if directory:
        paths.ensure_dir(directory)
    paths.atomic_write_text(path, json_mod.dumps(state, sort_keys=True) + "\n")


def clear_state(path) -> None:
    """Drop the outage: a missing file already reads cleared."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
