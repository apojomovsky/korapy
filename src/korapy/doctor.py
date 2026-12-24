"""Read-only health report: `korapy doctor`.

One report over the checks that already exist, plus the host checks that do
not. It installs nothing and changes no fleet state; its one write is
recording the run itself (`doctorrecord`) for the dashboard. A failing
check prints the command the maintainer would run, in the style of `korapy deps`.

Every external call comes through `Env`: `run` reads `loginctl` and the
slice dumps, `list_fn` lists the systemd user units, and the rest arrives
as plain data assembled by `production_env`. Only the CLI builds that;
tests inject fakes.
"""

import argparse
import functools
import getpass
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple
from korapy import (
    accounts,
    admission,
    backfill,
    boarddoctor,
    boardsweep,
    dashboardapi,
    deps,
    disk,
    diskcli,
    drivestate,
    freeze,
    heavy,
    hold,
    host_ledger,
    hub,
    hygiene,
    lane,
    launch,
    merge,
    mergesetup,
    models,
    ordering,
    paths,
    pause,
    pressure,
    profiles,
    projects,
    prompts,
    pushenv,
    quota,
    quota_ledger,
    quotacli,
    registry,
    repodoctor,
    repomaps,
    reviewrecord,
    resourcedoctor,
    resources,
    serve,
    settings,
    starve,
    sync,
    syncli,
    ticketlint,
    tracker,
    triagerelease,
    units,
)
from korapy import board as store

OK, UNREACHABLE, USAGE = 0, 3, 4

SCHEMA_VERSION = 1


#: The stale-claim window lives in `boardsweep` (`board.claimed_max_age_s`,
#: host-wide): this module reads it through
#: `boardsweep.claimed_max_age_limit`, never a setting of its own, so
#: the doctor and the loop share one window.


class Check(NamedTuple):
    """One row of the report: what was looked at, and how it reads."""

    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str
    fix: str


class AreaSite(NamedTuple):
    """One project's area-lock readings for the doctor rows.

    `prefix` is the resolved `drive.area_prefix` (empty means the lock
    is off); `area_column` whether any of the project's repos maps the
    board `area` column; `unreadable` how many `(pulls unreadable)`
    area refusals the journal holds for the project; `error` names
    the project's `drive.area_caps` misconfiguration (empty when the
    project resolves, so the pass stays the only surface then).
    """

    project: str
    prefix: str
    area_column: bool
    unreadable: int
    error: str = ""


class MergeAutoSite(NamedTuple):
    """One project's auto-merge reading for the doctor rows.

    `auto` is the resolved `merge.auto` for the project: true means
    the drive pass merges a ready pull request without the maintainer.
    """

    project: str
    auto: bool


class HubProbe(NamedTuple):
    """The hub version probe, gathered once by production, carried as data.

    `status` is one of "ok", "unreachable", "unauthorized" or
    "version-mismatch"; `detail` already names the hub and the failure.
    `hub_api` and `hub_schema` are the hub's reported versions, 0 when
    the hub never answered. Tests inject values; only production calls
    the network, exactly once per report.
    """

    status: str
    detail: str
    hub_api: int = 0
    hub_schema: int = 0


class ServeSnapshot(NamedTuple):
    """The served snapshot's build cost, gathered once by production.

    `build_s` is the last background build's duration, `age_s` the age
    the server is serving at, `error` the last rebuild failure while
    the server keeps serving the last good build (None when the last
    rebuild succeeded). Tests inject values; only production probes
    the local health route.
    """

    build_s: float | None
    age_s: float | None
    error: str | None


class DashboardApi(NamedTuple):
    """The dashboard API state, gathered once by production, as data.

    `status` is one of "ok", "down" or "not-installed": down covers a
    refused or timed-out probe and a wrong answer alike, since either
    leaves dashboard clients on stale numbers; not-installed means no
    API unit is installed and no client saved a copy, so nothing is
    probed. `addr` is the probed `host:port` (empty when not
    installed), `detail` the probe outcome, and `unit` the systemd unit
    state. Tests inject values; only production probes loopback.
    """

    status: str  # "ok" | "down" | "not-installed"
    addr: str
    detail: str
    unit: str


#: Seconds a snapshot build may take before the `serve-snapshot` row
#: warns: the TUI names its own read time past this bound, so a slower
#: build means a slow dashboard, never just a number.
SERVE_SNAPSHOT_WARN_S = 2.0


def _as_float(value: object) -> float | None:
    """`value` as a float, or None when it is missing or not numeric.

    The health payload is plain JSON from the local server: a wrong
    type here is report data ("unknown"), never a traceback.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


#: Seconds the doctor waits for the local serve health route: a bound
#: on the report, never a second slow read beside the server's own.
#: The single source lives in `serve` (shared with the loop's probe),
#: so this name stays for its readers without repeating the value.
SERVE_SNAPSHOT_TIMEOUT_S = serve.SERVE_READ_TIMEOUT_S


class HubAuth(NamedTuple):
    """This host's hub token file, gathered once by production, as data.

    `status` is one of "ok", "missing" or "bad" (unreadable, empty, or
    readable beyond its owner); `detail` names the file and the
    problem. Tests inject values.
    """

    status: str
    detail: str


class ProfileState(NamedTuple):
    """The profile readings for the report, gathered once by production.

    `parsed` are the validated declarations (empty when none is
    declared); `error` is why they are unusable (bad shape, unknown
    provider or runtime, unreadable pool), or None. `sources` maps each
    name to its winning source path and `shadowed` maps a shadowed name
    to the committed source the local table hides. `selections` are the
    local selections (None when the file is unreadable, with the reason
    in `selections_error`); `committed` are the committed defaults as
    `{"default", "repos", "roles"}`; `now` is the clock the override
    expiry is read against. Tests inject values.
    """

    parsed: Mapping[str, profiles.Profile]
    error: str | None
    sources: Mapping[str, str]
    shadowed: Mapping[str, str]
    selections: profiles.Selections | None
    selections_error: str | None
    committed: Mapping[str, object]
    now: float = 0.0


class Env(NamedTuple):
    """Everything `run_checks` reads. Only the first rows are required arguments."""

    dep_results: Sequence[deps.Result]
    account_problems: Sequence[str]
    settings_error: str | None
    state_error: str | None
    user: str
    unit_prefix: str
    run: Callable[[Sequence[str]], object]
    list_fn: Callable[[str], list]
    reader_errors: Sequence[tuple[str, str, str]]
    registry_rows: Sequence[tuple[Mapping, str]]
    registry_error: str | None = None
    #: The resolved `agents.max_time` in seconds for the max-time row.
    #: None means the caller has no reading, and then the report carries
    #: no max-time row.
    max_time_s: float | None = None
    #: The resolved `agents.reviewer_max_time` in seconds for the reviewer
    #: max-time row. None means it follows `agents.max_time`, and then
    #: the report carries no reviewer row.
    reviewer_max_time_s: float | None = None
    deps_error: str | None = None
    #: Roles with invalid prompt overrides, as "role: problem".
    prompts_invalid: Sequence[str] = ()
    #: Roles whose ejected prompt is older than the built-in.
    prompts_stale: Sequence[str] = ()
    #: The prompts check itself failed (usage or configuration error).
    prompts_error: str | None = None
    #: The disk pressure (`ok`, `low`, `critical`, `unknown`), or None when
    #: the caller has no reading: then the report carries no disk row.
    disk: str | None = None
    #: The test-lane readiness reading (`lane.Capacity`): None means the
    #: caller has no reading, and then the report carries no test-lane row.
    lane_readiness: lane.Capacity | None = None
    #: Live agent units whose launch environment lacks `KORAPY_LANE=1`:
    #: their suites run outside the lane. Empty means every live agent
    #: queues; None means the caller has no reading, and then no extra
    #: row is added. Only the CLI builds this; tests inject names.
    lane_unmarked: Sequence[str] | None = None
    #: The host-budget readings for the `resources*` rows. None means the
    #: caller has no reading, and then the report carries no resources row.
    resource_readings: resourcedoctor.ResourceReadings | None = None
    #: Repos in board mode to check, with the seams that check them:
    #: `board_fetch` resolves one board config to its live snapshot
    #: (raw fields, title, owner boards), `board_open_store` opens the
    #: store parity rows come from, and `board_items` lists the board's
    #: `(repo, number)` pairs for the missing-from-board row. Empty
    #: means no board repos, and then the report carries no board row.
    board_sites: Sequence[boarddoctor.BoardSite] = ()
    board_fetch: Callable[[settings.BoardConfig], object] | None = None
    board_open_store: Callable[[], store.Store] | None = None
    board_items: Callable[[settings.BoardConfig], object] | None = None
    #: The board assembly itself failed: one failing `board` row.
    board_error: str | None = None
    #: Projects whose remote-dependent rows are checked. Empty means the
    #: caller has no reading, and then the report carries no remote row.
    repo_sites: Sequence[repodoctor.RepoSite] = ()
    #: Problems with the project registry (bad registration files and
    #: policy entries that do not resolve): None means the caller has
    #: no reading, and then the report carries no `drive-projects` row.
    project_problems: Sequence[str] | None = None
    #: The drive timer state ("enabled", "disabled", "masked",
    #: "missing", or "unreachable: ..."): None means the caller has no
    #: reading, and then the report carries no `drive-timer` row.
    timer_state: str | None = None
    #: Why the installed pass units cannot report a dying loop (a
    #: service file predating the failure reporter, or a missing
    #: reporter unit), or None when the hook reads complete. None
    #: means the caller has no reading, and then the timer row carries
    #: no reinstall warning.
    drive_unit_stale: str | None = None
    #: The resolved `hub.url`: None or empty means single-host, and then
    #: the report carries no hub rows. Every hub call site branches on
    #: this once, so single-host behavior is the absence of the step.
    hub_url: str | None = None
    #: This host's hub token file. None means the caller has no reading,
    #: and then the report carries no `hub-token` row.
    hub_auth: HubAuth | None = None
    #: The hub version probe. None means the caller has no reading, and
    #: then the report carries no `hub` row.
    hub_probe: HubProbe | None = None
    #: The serve-snapshot reading: the probed `/v1/health` build cost,
    #: or the exception reading it raised. None means the caller has
    #: no reading, and then the report carries no `serve-snapshot` row.
    serve_snapshot_view: ServeSnapshot | Exception | None = None
    #: The dashboard API reading. None means the caller has no reading,
    #: and then the report carries no `dashboard-api` row; otherwise
    #: the row reports ok, down or not installed.
    dashboard_api_view: DashboardApi | Exception | None = None
    #: The profile readings. None means the caller has no reading, and
    #: then the report carries no profile row.
    profile_state: ProfileState | None = None
    #: The quota freshness view: the dict `quotacli.snapshot` returns,
    #: or the exception reading it raised. None means the caller has no
    #: reading, and then the report carries no quota row.
    quota_view: Mapping[str, object] | Exception | None = None
    #: Every resolving eligibility entry as (project, entry, source
    #: file), gathered once by production. None means the caller has no
    #: reading, and then the ok row stays generic; a bad entry is
    #: already a failing row through `project_problems`.
    project_policies: Sequence[tuple[str, str, str | None]] | None = None
    #: Operator disagreements on tracker repos shared across registered
    #: projects, gathered once by production. None means the caller has
    #: no reading, and then the report carries no `drive-operators`
    #: row.
    operator_problems: Sequence[str] | None = None
    #: Hold-label disagreements on tracker repos shared across
    #: registered projects, gathered once by production. None means
    #: the caller has no reading, and then the report carries no
    #: `drive-hold-labels` row.
    hold_label_problems: Sequence[str] | None = None
    #: Per-project area-lock readings, gathered once by production.
    #: None means the caller has no reading, and then the report
    #: carries no `area:*` rows.
    area_sites: Sequence[AreaSite] | None = None
    #: Per-project auto-merge readings, gathered once by production.
    #: None means the caller has no reading, and then the report
    #: carries no `merge-auto:*` rows.
    merge_auto_sites: Sequence[MergeAutoSite] | None = None
    #: The freeze reading: the dict `freeze.freeze_view` returns, the
    #: exception reading it raised, or None. None means the caller has
    #: no reading, and then the report carries no freeze row.
    freeze_view: Mapping[str, object] | Exception | None = None
    #: The `freeze.max_age_s` setting the staleness warning reads
    #: against, resolved once by production.
    freeze_max_age_s: int = freeze.DEFAULT_MAX_AGE_S
    #: The pause reading: the dict `pause.pause_view` returns, the
    #: exception reading it raised, or None. None means the caller has
    #: no reading, and then the report carries no pause row.
    pause_view: Mapping[str, object] | Exception | None = None
    #: The `pause.max_age_s` setting the staleness warning reads
    #: against, resolved once by production.
    pause_max_age_s: int = pause.DEFAULT_MAX_AGE_S
    #: The drive pass reading: the dict `load_pass_view` returns (with
    #: `pending_since`, the last `pass_start` with no `pass_end` after
    #: it, or None when every pass finished), or None. None means the
    #: caller has no reading, and then the report carries no
    #: `drive-pass` row.
    pass_view: Mapping[str, object] | None = None
    #: The daily start cap reading: the dict `load_day_cap_view`
    #: returns (with `used`, `cap` and `held`), the `{"error": ...}`
    #: refusal for a bad setting, or None. None means the caller has
    #: no reading, or the cap is off, and then the report carries no
    #: `drive-cap` row.
    day_cap_view: Mapping[str, object] | None = None
    #: The starvation reading: the dict `load_starvation_view`
    #: returns (with the active `episode`, or None when the fleet is
    #: quiet), the `{"error": ...}` refusal for an unreadable watchdog
    #: input, or None. None means the watchdog has no reading yet, and
    #: then the report carries no `starvation` row.
    starvation_view: Mapping[str, object] | None = None
    #: The per-project read-starvation reading: the dict
    #: `load_read_starvation_view` returns (with the consecutive
    #: counts, empty when every project syncs within its share), the
    #: `{"error": ...}` refusal for an unreadable record, or None.
    #: None means the pass recorded no read starvation yet, and then
    #: the report carries no `read-starvation` rows.
    read_starvation_view: Mapping[str, object] | None = None
    #: The machine-wide pacer-starvation reading: the dict
    #: `load_pacer_starvation_view` returns (with the consecutive
    #: stalled-pass count, empty when every pass syncs within the
    #: bucket), the `{"error": ...}` refusal for an unreadable
    #: record, or None. None means no pass ended early at the bucket
    #: yet, and then the report carries no `pacer-starvation` row.
    pacer_starvation_view: Mapping[str, object] | None = None
    #: The selected GitHub transport (`"http"` or `"gh"`), resolved
    #: once by production. None means the caller has no reading, and
    #: then the report carries no `github-transport` row.
    github_transport: str | None = None
    #: The bucket's cumulative charged points (the `charged_totals`
    #: mapping), read once by production. None means the caller has
    #: no reading, and then the charged half of the `github-charges`
    #: row reads as unknown.
    pacer_charged_view: Mapping[str, object] | None = None
    #: The last recorded GitHub budget (the `budget.load` mapping),
    #: read once by production. None means the caller has no reading,
    #: and then the measured half of the `github-charges` row reads
    #: as unknown.
    github_budget_view: Mapping[str, object] | None = None
    #: The clone's merge readings, gathered once by production. None
    #: means the caller has no reading, and then the report carries
    #: no `merge-setup` row.
    merge_setup: mergesetup.MergeSetup | None = None
    #: The hold label the `held-tickets` row reads through the board
    #: store seam. None means the caller has no reading, and then the
    #: report carries no `held-tickets` row.
    held_label: str | None = None
    #: Seconds a held ticket may sit unchanged before the
    #: `held-tickets` row names it, resolved once by production.
    held_max_age_s: int = hold.DEFAULT_HOLD_MAX_AGE_S
    #: Seconds a claimed card may sit with no live agent and no open
    #: pull request before the `worker-stalled` row names it, resolved
    #: once by production through `boardsweep.claimed_max_age_limit`.
    worker_stalled_max_age_s: int = boardsweep.DEFAULT_CLAIMED_MAX_AGE_S
    #: Why the hygiene rules are unusable, or None. Set means the
    #: report carries a failing `hygiene` row; None with `hygiene_uncovered`
    #: None means no reading and no row.
    hygiene_error: str | None = None
    #: Per-ticket artifact paths under a base no rule covers, or None
    #: for no reading. A list (possibly empty) means the report carries
    #: the `hygiene` row: warn when non-empty, ok when empty.
    hygiene_uncovered: Sequence[str] | None = None
    #: Token-carrying paths under a ticket-keyed root that match no
    #: rule's template (planning never makes them candidates), or None
    #: for no reading. Named separately in the `hygiene` row detail.
    hygiene_shadowed: Sequence[str] | None = None
    #: Declared-root entries the sweep cannot delete (owned by another
    #: user, for example a container build that ran as root), or None
    #: for no reading. The `hygiene` row warns naming the rule and the
    #: project, with the fix.
    hygiene_root_owned: Sequence[str] | None = None
    #: The recent drive journal tail (parsed dict rows, oldest first),
    #: or None for no reading. The `held-transient` row judges held
    #: tickets against it, so a missing tail means no row.
    journal_tail: Sequence[Mapping[str, object]] | None = None
    #: The backfill report reading: the dict `load_backfill_view`
    #: returns (with the config, today's used count and cap), the
    #: `{"error": ...}` refusal for an unreadable config or day
    #: count, or None. None means the settings never resolved, and
    #: then the report carries no `backfill` row.
    backfill_view: Mapping[str, object] | None = None
    #: The triage-release report reading: the dict
    #: `load_triage_release_view` returns (with the config, today's
    #: used count and cap), the `{"error": ...}` refusal for an
    #: unreadable config or day count, or None. None means the
    #: settings never resolved, and then the report carries no
    #: `triage-release` row.
    triage_release_view: Mapping[str, object] | None = None
    #: Per-project short-to-tracker maps for the `worker-stalled` row's
    #: store join, or None for the raw spelling join. None means the
    #: caller has no reading, and then known short spellings never match
    #: their tracker rows.
    repo_maps: Mapping[str, object] | None = None
    #: The ``(repo, number)`` ticket keys holding an open linked pull
    #: for the `worker-stalled` row, read once by production through
    #: `load_worker_stalled_pulls`. None means the listing is unknown,
    #: and then the row lists every card, as today.
    worker_stalled_pulls: frozenset | None = None
    #: Per tracker repo ``board.hold_label`` for the `worker-stalled`
    #: row, read once by production through
    #: `load_worker_stalled_hold_labels`. None means no reading, and
    #: then the row falls back to the host `held_label`, as today.
    worker_stalled_hold_labels: Mapping[str, object] | None = None
    #: The TUI saved-copy check failure, resolved once by production.
    #: None means the caller has no reading, and then the report
    #: carries no `tui-saved-copy` row.
    tui_saved_copy_error: str | None = None


def _check_deps(results: Sequence[deps.Result], error: str | None = None) -> list[Check]:
    if error is not None:
        return [
            Check(
                "deps",
                "fail",
                error,
                "reinstall korapy so system_deps.toml parses, then run `korapy deps`",
            )
        ]
    failed = [r for r in results if r.problem and not r.dep.optional]
    if not failed:
        total = len([r for r in results if not r.dep.optional])
        return [Check("deps", "ok", f"{total} required programs present", "")]
    checks = []
    for result in failed:
        fix = " ".join(deps.fixes([result]))
        checks.append(Check(f"deps:{result.dep.name}", "fail", result.problem or "", fix))
    return checks


def _check_accounts(problems: Sequence[str]) -> Check:
    if not problems:
        return Check("accounts", "ok", "the accounts file is usable", "")
    return Check(
        "accounts",
        "fail",
        "; ".join(problems),
        "correct the named [[provider]] entry in accounts.toml (see `korapy deps`)",
    )


def _check_settings(error: str | None) -> Check:
    if error is None:
        return Check("settings", "ok", "the host config and korapy.toml resolve", "")
    return Check(
        "settings",
        "fail",
        error,
        "fix the named file, then `korapy config show` to confirm it resolves",
    )


def _check_state_dirs(error: str | None) -> Check:
    if error is None:
        return Check(
            "state-dir",
            "ok",
            "the state and config dirs are writable and owner-only",
            "",
        )
    return Check("state-dir", "fail", error, "create the directory or fix its permissions")


def check_tui_saved_copy(env: Mapping[str, str] | None = None) -> str | None:
    """None when the TUI saved-copy dir and files are owner-only.

    The saved-copy root resolves through `paths` (never built here),
    one file per server address. A missing dir is None (no copy saved
    yet); an existing group- or world-writable dir or saved-copy file
    fails, and the `state-dir` owner-only rule applies: the operator
    fixes it by hand with `chmod`. Unreadable entries fail closed like
    the state-dir probe does.
    """
    try:
        target = paths.tui_saved_copy_dir(env)
    except paths.PathError as err:
        return str(err)
    if not os.path.exists(target):
        return None
    if not os.path.isdir(target):
        return f"{target} is not a directory: remove it so the TUI can save a copy"
    if paths.is_group_or_world_writable(target):
        return f"{target} is group- or world-writable: run `chmod 700` on the TUI saved-copy dir"
    try:
        names = sorted(os.listdir(target))
    except OSError as err:
        return f"{target} is not readable: {err}"
    for name in names:
        if not name.startswith(paths.TUI_SAVED_COPY_PREFIX) or not name.endswith(".json"):
            continue
        full = os.path.join(target, name)
        if os.path.isfile(full) and paths.is_group_or_world_writable(full):
            return f"{full} is group- or world-writable: run `chmod 600` on the TUI saved-copy file"
    return None


def _check_tui_saved_copy(error: str | None) -> Check:
    if error is None:
        return Check(
            "tui-saved-copy",
            "ok",
            "the TUI saved-copy dir and files are owner-only",
            "",
        )
    return Check(
        "tui-saved-copy", "fail", error, "fix the named mode so only the owner can read it"
    )


def _check_linger(user: str, run: Callable[[Sequence[str]], object]) -> Check:
    argv = ["loginctl", "show-user", user, "--property=Linger"]
    try:
        proc = run(argv)
    except (OSError, subprocess.SubprocessError) as err:
        return Check("linger", "fail", f"loginctl cannot be reached: {err}", _linger_fix())
    if getattr(proc, "returncode", 1) != 0:
        err = (getattr(proc, "stderr", "") or "").strip()
        detail = f"loginctl cannot be reached{(': ' + err) if err else ''}"
        return Check("linger", "fail", detail, _linger_fix())
    out = getattr(proc, "stdout", "") or ""
    if "Linger=yes" in out:
        return Check("linger", "ok", f"linger is on for {user}", "")
    return Check(
        "linger",
        "warn",
        f"linger is off for {user}; agents die at logout",
        'run `loginctl enable-linger "$USER"`',
    )


def _linger_fix() -> str:
    return "log in on the host console so the user manager starts"


_MANAGER_BUS_FIX = "log in again so the user manager starts, then list the user units"


def _check_manager(prefix: str, list_fn: Callable[[str], list]) -> Check:
    try:
        found = list_fn(prefix)
    except units.Unreachable as err:
        return Check("user-manager", "fail", str(err), _MANAGER_BUS_FIX)
    except units.UnitsError as err:
        return Check(
            "user-manager",
            "fail",
            str(err),
            "fix `agents.unit_prefix` in the host config, then run `korapy doctor` again",
        )
    return Check("user-manager", "ok", f"the user manager answers ({len(found)} units)", "")


def _check_drive_timer(state: str | None, unit_stale: str | None = None) -> list[Check]:
    """The drive timer rows: no row without a reading, warn when the pass
    would never wake on its own, fail when the manager cannot be asked.

    `unit_stale` is the install step's own verdict on the installed
    units (None when the hook reads complete): an installed timer
    whose service predates the failure reporter warns with the
    reinstall fix, so a dying loop is reported even when the loop
    cannot report itself.
    """
    if state is None:
        return []
    if state == "enabled":
        rows = [
            Check(
                "drive-timer",
                "ok",
                f"the user timer {drivestate.TIMER_NAME} is enabled",
                "",
            )
        ]
    elif state == "disabled":
        rows = [
            Check(
                "drive-timer",
                "warn",
                f"the user timer {drivestate.TIMER_NAME} is installed but not enabled",
                "run `korapy drive install-timer`",
            )
        ]
    elif state == "masked":
        rows = [
            Check(
                "drive-timer",
                "warn",
                f"the user timer {drivestate.TIMER_NAME} is masked and cannot start",
                f"run `systemctl --user unmask {drivestate.TIMER_NAME}`, "
                "then `korapy drive install-timer`",
            )
        ]
    elif state.startswith("unreachable:"):
        return [Check("drive-timer", "fail", state, _MANAGER_BUS_FIX)]
    else:
        rows = [
            Check(
                "drive-timer",
                "warn",
                f"the user timer {drivestate.TIMER_NAME} is not installed ({state})",
                "run `korapy drive install-timer`",
            )
        ]
    if unit_stale and state in ("enabled", "disabled", "masked"):
        rows.append(Check("drive-timer", "warn", unit_stale, "run `korapy drive install-timer`"))
    return rows


def _check_drive_projects(
    problems: Sequence[str] | None,
    policies: Sequence[tuple[str, str, str | None]] | None = None,
) -> list[Check]:
    """The registry row: no row without a reading, one fail row joining
    every bad registration and every unreadable policy entry, else one
    ok row naming the file each resolving entry loaded from."""
    if problems is None:
        return []
    if problems:
        return [
            Check(
                "drive-projects",
                "fail",
                "; ".join(problems),
                "fix the named registration file or policy entry, then run `korapy doctor` again",
            )
        ]
    if policies:
        joined = "; ".join(
            f"project {name}: {entry!r} loaded from {source}"
            if source
            else f"project {name}: {entry!r} loaded"
            for name, entry, source in policies
        )
        return [
            Check(
                "drive-projects",
                "ok",
                f"every registration loads and every policy entry resolves: {joined}",
                "",
            )
        ]
    return [
        Check(
            "drive-projects",
            "ok",
            "every registration loads and every policy entry resolves",
            "",
        )
    ]


def _check_drive_operators(problems: Sequence[str] | None) -> list[Check]:
    """The `drive-operators` row: no row without a reading.

    None means the caller has no reading: no row. A disagreement fails:
    two projects map one tracker repo with different operator lists, so
    the pass refuses (exit 4) naming both. No disagreement is ok.
    """
    if problems is None:
        return []
    if problems:
        return [
            Check(
                "drive-operators",
                "fail",
                "; ".join(problems),
                "make tracker.operators agree on the shared tracker repo,"
                " then run `korapy doctor` again",
            )
        ]
    return [
        Check(
            "drive-operators",
            "ok",
            "every tracker repo shared across projects agrees on operators",
            "",
        )
    ]


def _check_drive_hold_labels(problems: Sequence[str] | None) -> list[Check]:
    """The `drive-hold-labels` row: no row without a reading.

    None means the caller has no reading: no row. A disagreement
    fails: two projects map one tracker repo with different
    `board.hold_label` values, so the pass refuses (exit 4) naming
    both projects and both values. No disagreement is ok.
    """
    if problems is None:
        return []
    if problems:
        return [
            Check(
                "drive-hold-labels",
                "fail",
                "; ".join(problems),
                "make board.hold_label agree on the shared tracker repo,"
                " then run `korapy doctor` again",
            )
        ]
    return [
        Check(
            "drive-hold-labels",
            "ok",
            "every tracker repo shared across projects agrees on the hold label",
            "",
        )
    ]


def _check_area_sites(sites: Sequence[AreaSite] | None) -> list[Check]:
    """Area-lock warnings: label/board clashes and outage stalls.

    None means the caller has no reading: no rows. A project opted in
    (non-empty prefix) that also maps the board `area` column warns:
    the lock reads only the labels and the board field never counts.
    A project with two or more `(pulls unreadable)` area refusals in
    the journal warns: the lock is serializing on an outage, and
    `drive.area_fail_open` is the escape hatch during a known outage.
    A project whose area configuration fails to resolve warns naming
    the message, so the misconfiguration surfaces here and not only
    in the drive pass that refuses its starts.
    """
    if sites is None:
        return []
    found = []
    for site in sites:
        if site.error:
            found.append(
                Check(
                    f"area:{site.project}",
                    "warn",
                    f"project {site.project} has an invalid area configuration: {site.error}",
                    "fix drive.area_caps for the project, then run `korapy doctor` again",
                )
            )
        if site.prefix and site.area_column:
            found.append(
                Check(
                    f"area:{site.project}",
                    "warn",
                    f"project {site.project} maps a board area column and uses "
                    "area labels: the lock reads only the labels",
                    "remove the area_column mapping or stop using area: labels, "
                    "then run `korapy doctor` again",
                )
            )
        if site.prefix and site.unreadable >= 2:
            found.append(
                Check(
                    f"area:{site.project}",
                    "warn",
                    f"project {site.project} shows {site.unreadable} area refusals "
                    "with (pulls unreadable): the lock is serializing on an outage",
                    "set drive.area_fail_open during a known outage, then run "
                    "`korapy doctor` again",
                )
            )
    return found


def _check_merge_auto(sites: Sequence[MergeAutoSite] | None) -> list[Check]:
    """Auto-merge warnings, one per opted-in project.

    None means the caller has no reading: no rows. A project with
    `merge.auto` on warns: the drive pass merges a ready pull
    request there without the maintainer, so the opt-in stays visible
    after the default flip. A project with it off (the default)
    reports nothing.
    """
    if sites is None:
        return []
    found = []
    for site in sites:
        if site.auto:
            found.append(
                Check(
                    f"merge-auto:{site.project}",
                    "warn",
                    f"project {site.project} sets merge.auto = true: the drive pass "
                    "merges a ready pull request without the maintainer",
                    "set merge.auto = false in korapy.toml to report readiness only, "
                    "then run `korapy doctor` again",
                )
            )
    return found


def _check_readers(errors: Sequence[tuple[str, str, str]]) -> list[Check]:
    if not errors:
        return [Check("quota-readers", "ok", "every configured reader loads", "")]
    named = []
    for provider, entry, error in errors:
        name = provider or entry
        named.append(
            Check(
                f"quota-readers:{name}" if name else "quota-readers",
                "fail",
                error,
                "correct the reader entry in accounts.toml (see `korapy deps`)",
            )
        )
    return named


def check_serve_snapshot(view: ServeSnapshot | Exception | None) -> list[Check]:
    """The `serve-snapshot` row, pure over the probed health reading.

    None means the caller has no reading (the server is not running
    under this report): no row. An exception is one failing row: the
    health route answered wrongly. A build slower than
    `SERVE_SNAPSHOT_WARN_S` warns with its duration, and a served
    stale build warns with the rebuild failure, so a 6 s build reads
    as slow, never as unreachable. Anything else reads ok with the
    build time and the served age.
    """
    if view is None:
        return []
    if isinstance(view, Exception):
        return [
            Check(
                "serve-snapshot",
                "fail",
                f"serve health unreadable: {view}",
                "check that `korapy serve` is running and serves `/v1/health`",
            )
        ]
    build_s = _as_float(view.build_s)
    age_s = _as_float(view.age_s)
    build = f"{build_s:.3f} s" if build_s is not None else "unknown"
    age = f"{age_s:.0f} s" if age_s is not None else "unknown"
    if view.error is not None:
        return [
            Check(
                "serve-snapshot",
                "warn",
                f"serving last good build (age {age}) while the rebuild fails: {view.error}",
                "check the server log; the next background rebuild retries",
            )
        ]
    if build_s is not None and build_s > SERVE_SNAPSHOT_WARN_S:
        return [
            Check(
                "serve-snapshot",
                "warn",
                f"snapshot build {build} is slower than the {SERVE_SNAPSHOT_WARN_S} s read bound",
                "profile the snapshot build and bound the slow sections;"
                " `serve.snapshot_ttl_s` only spaces rebuilds",
            )
        ]
    return [Check("serve-snapshot", "ok", f"snapshot build {build}, serving age {age}", "")]


def check_dashboard_api(view: DashboardApi | Exception | None) -> list[Check]:
    """The `dashboard-api` row, pure over the probed API state.

    None means the caller has no reading: no row. An exception is one
    failing row: the probe itself fell over. Not-installed reads ok
    with its reason (nothing to watch, so nothing fails). Ok names the
    probed address and the unit state. Down fails naming the cause and
    the unit state, so a dead consumer-facing service exits with the
    gate-said-no code; the fix names checking `korapy serve`, whose
    unit restarts it when it stops (reporting only, never a restart).
    """
    if view is None:
        return []
    if isinstance(view, Exception):
        return [
            Check(
                "dashboard-api",
                "fail",
                f"dashboard api unreadable: {view}",
                "check that `korapy serve` is running and serves `/v1/health`",
            )
        ]
    if view.status == "not-installed":
        return [Check("dashboard-api", "ok", f"dashboard api not installed: {view.detail}", "")]
    if view.status == "ok":
        return [
            Check(
                "dashboard-api",
                "ok",
                f"dashboard api answers at {view.addr} (unit {view.unit})",
                "",
            )
        ]
    return [
        Check(
            "dashboard-api",
            "fail",
            f"dashboard api down at {view.addr}: {view.detail} (unit {view.unit})",
            "check that `korapy serve` is running (its unit restarts it when it stops)",
        )
    ]


def check_quota(view: Mapping[str, object] | Exception | None) -> list[Check]:
    """Per-provider quota freshness rows, pure over a snapshot view.

    None means the caller has no reading: no rows. An exception is
    one warn row: the pool or ledger could not be read. A fresh
    provider reads ok with its age; a stale one warns with the reason
    ("never ran", "reader failed", "too old"), so a dead reader never
    fails the report: admission already treats it as unknown, and the
    fix names the refresh that would heal it.
    """
    if view is None:
        return []
    if isinstance(view, Exception):
        return [
            Check(
                "quota",
                "warn",
                f"quota ledger unreadable: {view}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    providers = view.get("providers", {}) if isinstance(view, dict) else {}
    if not isinstance(providers, dict):
        providers = {}
    now = view.get("now") if isinstance(view, dict) else None
    rows = []
    for name in sorted(providers):
        info = providers[name] if isinstance(providers[name], dict) else {}
        state = info.get("state", "unknown")
        read_at = info.get("read_at")
        try:
            age = (
                quotacli.format_age(now - read_at)
                if read_at is not None and now is not None
                else quotacli.format_age(None)
            )
        except TypeError:
            age = quotacli.format_age(None)
        reason = quotacli.stale_reason(info)
        if reason is None:
            rows.append(Check(f"quota:{name}", "ok", f"{state}, read {age}", ""))
            continue
        detail = f"{state}, stale: {reason}, read {age}"
        if reason == quotacli.READER_FAILED and info.get("error") is not None:
            detail += f": {info['error']}"
        rows.append(
            Check(
                f"quota:{name}",
                "warn",
                detail,
                f"run `korapy quota refresh {name}`, then run `korapy doctor` again",
            )
        )
    return rows


def _check_registry(rows: Sequence[tuple[Mapping, str]], error: str | None = None) -> Check:
    if error is not None:
        return Check(
            "registry",
            "fail",
            error,
            "make the state dir usable, then run `korapy doctor` again",
        )
    counts = {"live": 0, "stale": 0, "finished": 0}
    unticketed = 0
    for entry, state in rows:
        counts[state] = counts.get(state, 0) + 1
        if state == registry.LIVE and registry.ticket_of(entry) is None:
            unticketed += 1
    total = len(rows)
    detail = (
        f"{total} entries (live={counts.get('live', 0)}, "
        f"stale={counts.get('stale', 0)}, finished={counts.get('finished', 0)})"
    )
    if not unticketed:
        return Check("registry", "ok", detail, "")
    return Check(
        "registry",
        "warn",
        f"{detail}; {unticketed} live agents hold no ticket",
        "the agent should register its ticket (`korapy agent register --repo REPO --number N`)",
    )


def _format_span(seconds) -> str:
    """`seconds` as a short span: "45s", "30m", "4h", "2d". Pure."""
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


def _longest_run(rows) -> float | None:
    """The longest finished span in `rows`, or None when none reads.

    Pure: only finished rows with a readable non-negative span count.
    """
    longest = None
    for entry, state in rows or ():
        if state != registry.FINISHED:
            continue
        if not isinstance(entry, Mapping):
            continue
        start, end = entry.get("started_at"), entry.get("ended_at")
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
        ):
            continue
        try:
            run = float(end) - float(start)
        except (TypeError, ValueError, OverflowError):
            continue
        if run < 0:
            continue
        longest = run if longest is None else max(longest, run)
    return longest


def _max_time_rows(name, limit_s, rows, run_noun) -> list[Check]:
    """The one wall-clock row for `run_noun` runs: ok when the limit covers
    the longest, warn when a recent run outran it.

    Pure over the resolved limit and the registry rows. None means the
    caller has no reading: no row. No finished run with a readable span
    means nothing to compare: no row either.
    """
    if limit_s is None:
        return []
    longest = _longest_run(rows)
    if longest is None:
        return []
    if longest <= limit_s:
        return [
            Check(
                name,
                "ok",
                f"the {run_noun}wall-clock limit ({_format_span(limit_s)}) covers "
                f"the longest recent finished {run_noun}run ({_format_span(longest)})",
                "",
            )
        ]
    return [
        Check(
            name,
            "warn",
            f"the {run_noun}wall-clock limit ({_format_span(limit_s)}) is shorter than "
            f"the longest recent finished {run_noun}run ({_format_span(longest)})",
            f"raise `{name}` in korapy.toml, then run `korapy doctor` again",
        )
    ]


def check_max_time(limit_s, rows, reviewer_limit_s=None) -> list[Check]:
    """The wall-clock rows: warn when a limit is shorter than the longest
    recent finished run from the registry.

    Pure over the resolved limits and the registry rows. Without a
    reviewer override every finished run reads against `agents.max_time`,
    one row. With one, worker runs read against `agents.max_time` and
    reviewer runs (entries with the reviewer role) against
    `agents.reviewer_max_time`, one row per role that has a finished
    run, so a reviewer limit that would now kill reviewer runs warns
    even when the worker limit covers them. Either row warns so the
    operator raises the limit before the unit starts killing agents
    that were nearly done.
    """
    if reviewer_limit_s is None:
        return _max_time_rows("agents.max_time", limit_s, rows, "")
    worker = [
        (entry, state)
        for entry, state in (rows or ())
        if not (isinstance(entry, Mapping) and entry.get("role") == reviewrecord.REVIEWER_ROLE)
    ]
    reviewing = [
        (entry, state)
        for entry, state in (rows or ())
        if isinstance(entry, Mapping) and entry.get("role") == reviewrecord.REVIEWER_ROLE
    ]
    return [
        *_max_time_rows("agents.max_time", limit_s, worker, ""),
        *_max_time_rows("agents.reviewer_max_time", reviewer_limit_s, reviewing, "reviewer "),
    ]


def _check_prompts(invalid: Sequence[str], stale_roles: Sequence[str], error: str | None) -> Check:
    if error is not None:
        return Check(
            "prompts",
            "fail",
            error,
            "fix the prompts configuration, then run `korapy prompts check`",
        )
    if invalid:
        return Check(
            "prompts",
            "fail",
            f"invalid prompt overrides: {'; '.join(invalid)}",
            "fix the placeholders or re-eject the template",
        )
    if stale_roles:
        return Check(
            "prompts",
            "warn",
            f"built-in changed since eject: {', '.join(stale_roles)}",
            "review the diff and re-eject with --force",
        )
    return Check("prompts", "ok", "the role prompts are built-in or valid overrides", "")


def _check_disk(pressure: str | None) -> list[Check]:
    """The disk row, reusing the report's row shape. No reading, no row."""
    if pressure is None:
        return []
    if pressure == "ok":
        return [Check("disk", "ok", "disk pressure ok", "")]
    if pressure == "low":
        return [
            Check(
                "disk",
                "warn",
                "disk pressure low: free space is under a threshold",
                "reclaim space: `korapy disk` plans, `korapy disk --apply` removes",
            )
        ]
    if pressure == "critical":
        return [
            Check(
                "disk",
                "fail",
                "disk pressure critical: free space is under half a threshold",
                "reclaim space now: `korapy disk` plans, `korapy disk --apply` removes",
            )
        ]
    return [
        Check(
            "disk",
            "warn",
            "disk pressure unknown: a filesystem could not be read",
            "check the state, cache and sessions dirs, then run `korapy doctor` again",
        )
    ]


#: The detail suffix naming rule-root entries no template manages.
_SHADOWED_SUFFIX = "entries under a rule root match no ticket template (never candidates)"


def _shadowed_suffix(shadowed) -> str:
    if not shadowed:
        return ""
    return f"; {_SHADOWED_SUFFIX}: {', '.join(shadowed)}"


def check_hygiene(error, uncovered, shadowed=(), root_owned=()) -> list[Check]:
    """The hygiene row: fail on unusable rules, warn on uncovered artifacts.

    `error` names rules that cannot run (bad shape): fail loudly,
    never silently doing nothing. `uncovered`
    lists per-ticket artifact paths under a base no rule covers: warn
    naming them. `shadowed` lists token-carrying paths under a
    ticket-keyed root that match no rule's template: named separately
    in the detail, never as covered. `root_owned` lists declared-root
    entries the sweep cannot delete, each naming its rule and project:
    warned with the fix. `(None, None)` carries no reading and no row.
    """
    if error is not None:
        return [
            Check(
                "hygiene",
                "fail",
                f"hygiene rules are unusable: {error}",
                "fix the [hygiene.*] tables in korapy.toml, then run `korapy doctor` again",
            )
        ]
    if uncovered is None:
        return []
    rows = []
    if uncovered:
        rows.append(
            Check(
                "hygiene",
                "warn",
                f"per-ticket artifacts with no covering rule: {', '.join(uncovered)}"
                f"{_shadowed_suffix(shadowed)}",
                'declare a [hygiene.<name>] dir rule with selector "worktree" '
                "in korapy.toml, then run `korapy doctor` again",
            )
        )
    if root_owned:
        rows.append(
            Check(
                "hygiene",
                "warn",
                f"root-owned files the sweep cannot delete: {', '.join(root_owned)}",
                "run the build container as the invoking user, then run `korapy doctor` again",
            )
        )
    if rows:
        return rows
    return [
        Check(
            "hygiene",
            "ok",
            f"hygiene rules cover the per-ticket artifacts{_shadowed_suffix(shadowed or ())}",
            "",
        )
    ]


def _check_lane(env: Env) -> list[Check]:
    """The test-lane rows: none without any reading, else the verdict.

    Pure over the `lane.Capacity` and the unmarked units in the env: a
    hot host or a saturated lane warns with the numbers, so the cap is
    raised on data; anything else is ok with headroom named. Live
    agent units whose launch environment lacks `KORAPY_LANE=1` warn on
    their own row, since their suites run outside the lane while the
    readiness row stays green.
    """
    if env.lane_readiness is None and not env.lane_unmarked:
        return []
    checks = []
    if env.lane_unmarked:
        names = ", ".join(sorted(set(env.lane_unmarked)))
        checks.append(
            Check(
                "test-lane",
                "warn",
                f"agent units outside the test lane: {names} run with no "
                "KORAPY_LANE=1 in their launch environment, so their suites "
                "never queue",
                "relaunch the units from this korapy so the overlay exports KORAPY_LANE=1",
            )
        )
    if env.lane_readiness is not None:
        status, detail, fix = lane.readiness_verdict(env.lane_readiness)
        checks.append(Check("test-lane", status, detail, fix))
    return checks


def _check_resources(env: Env) -> list[Check]:
    """The host-budget rows: no row without a reading, else one per aspect."""
    if env.resource_readings is None:
        return []
    return [
        Check(row.name, row.status, row.detail, row.fix)
        for row in resourcedoctor.check(env.resource_readings)
    ]


def _check_boards(env: Env) -> list[Check]:
    """One row per repo in board mode, mapped from the board slice."""
    if env.board_error is not None:
        return [
            Check(
                "board",
                "fail",
                env.board_error,
                "fix the ops root's korapy.toml, then run `korapy doctor` again",
            )
        ]
    return [
        Check(row.name, row.status, row.detail, row.fix)
        for row in boarddoctor.check_sites(
            env.board_sites,
            fetch=env.board_fetch,
            open_store=env.board_open_store,
            board_items=env.board_items,
        )
    ]


def check_freeze(view: Mapping[str, object] | Exception | None, max_age_s: int) -> list[Check]:
    """The `drive-freeze` row: no row without a reading.

    A standing freeze reads ok with its reason and gate; past
    `max_age_s` it warns, so a crash-orphaned freeze never blocks
    starts silently. An unreadable freeze file fails: the loop holds
    on broken state and the operator must repair it.
    """
    if view is None:
        return []
    if isinstance(view, Exception):
        return [
            Check(
                "drive-freeze",
                "fail",
                f"freeze state unreadable: {view}",
                "repair or remove the freeze file, then run `korapy doctor` again",
            )
        ]
    reason = view.get("reason") or "no reason recorded"
    raw_until = view.get("until")
    until = [str(ref) for ref in raw_until] if isinstance(raw_until, list) else []
    age = view.get("age_s")
    detail = f"frozen: {reason}"
    if until:
        detail += f" (until {', '.join(until)} merge)"
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        age_text = "age unknown"
        stale = False
    else:
        age_text = f"age {quotacli.format_age(age)}"
        stale = age > max_age_s
    detail += f", {age_text}"
    if not stale:
        return [Check("drive-freeze", "ok", detail, "")]
    return [
        Check(
            "drive-freeze",
            "warn",
            f"{detail}: older than the {max_age_s}s freeze window",
            "run `korapy freeze end` to resume dispatch",
        )
    ]


def check_pause(view: Mapping[str, object] | Exception | None, max_age_s: int) -> list[Check]:
    """The `drive-pause` row: no row without a reading.

    A standing pause reads ok with its kind, reason and age; past
    `max_age_s` it warns, so a forgotten hand-held pause never blocks
    dispatch silently. A frozen-only stand carries no row: the
    `drive-freeze` row already owns it. An unreadable pause state
    fails: the loop holds on broken state and the operator must repair
    it.
    """
    if view is None:
        return []
    if isinstance(view, Exception):
        return [
            Check(
                "drive-pause",
                "fail",
                f"pause state unreadable: {view}",
                "repair or remove the pause files, then run `korapy doctor` again",
            )
        ]
    if view.get("kind") == "frozen":
        return []
    kind = view.get("kind")
    kind_text = f" ({kind})" if kind in ("soft", "hard") else ""
    reason = view.get("reason") or "no reason recorded"
    age = view.get("age_s")
    detail = f"paused{kind_text}: {reason}"
    if isinstance(age, bool) or not isinstance(age, (int, float)):
        age_text = "age unknown"
        stale = False
    else:
        age_text = f"age {quotacli.format_age(age)}"
        stale = age > max_age_s
    detail += f", {age_text}"
    if not stale:
        return [Check("drive-pause", "ok", detail, "")]
    return [
        Check(
            "drive-pause",
            "warn",
            f"{detail}: older than the {max_age_s}s pause window",
            "run `korapy resume` to resume dispatch",
        )
    ]


def check_drive_pass(
    view: Mapping[str, object] | None, *, now: float, timeout_s: float
) -> list[Check]:
    """The `drive-pass` row: quiet unless a pass started with no end past the timeout.

    No reading, a finished journal (every `pass_start` matched by a
    later `pass_end`), or a pass still inside its start timeout carries
    no row. A `pass_start` older than `timeout_s` with no `pass_end`
    after it warns: the pass may be hung holding the drive lock, and
    the service timeout is the bound it should already have tripped.
    """
    if view is None:
        return []
    pending = view.get("pending_since")
    if not isinstance(pending, (int, float)) or isinstance(pending, bool):
        return []
    if now - pending <= timeout_s:
        return []
    age = quotacli.format_age(now - pending)
    return [
        Check(
            "drive-pass",
            "warn",
            f"a drive pass started {age} ago with no pass end "
            f"(older than the {int(timeout_s)}s pass start timeout)",
            "check whether a drive pass is still running, then run `korapy drive` again",
        )
    ]


def check_branch_unknown(view: Mapping[str, object] | None) -> list[Check]:
    """The `drive-branches` row: warn while a repo has no settled CI signal.

    No reading, or the last pass finding every repository with a
    settled default-branch signal, carries no row. Otherwise one warn
    row names the repositories the last pass read as unknown (no
    posted status and no check run on the default branch head),
    through the same `no signal on the default branch` wording the
    pass prints, plus the repositories read as still running (runs in
    flight, no completed failure), through the pass's `still running`
    wording. Warn-only, so the row never flips the exit code on its
    own: neither unknown nor running ever pauses fresh starts or
    auto-merge.
    """
    if view is None or not isinstance(view, dict):
        return []
    repos = view.get("unknown_branches")
    running = view.get("running_branches")
    if repos is None:
        repos = []
    if running is None:
        running = []
    if not isinstance(repos, list) or not all(isinstance(repo, str) and repo for repo in repos):
        repos = []
    if not isinstance(running, list) or not all(isinstance(repo, str) and repo for repo in running):
        running = []
    if not repos and not running:
        return []
    parts = []
    if repos:
        parts.append(
            f"no signal on the default branch: {', '.join(repos)} "
            "(unknown never pauses fresh starts or auto-merge)"
        )
    if running:
        parts.append(
            f"default branch checks still running: {', '.join(running)} "
            "(running never pauses fresh starts or auto-merge)"
        )
    return [
        Check(
            "drive-branches",
            "warn",
            "; ".join(parts),
            "add CI checks to the default branch, or ignore: neither unknown nor running pauses",
        )
    ]


def check_day_cap(view: Mapping[str, object] | None, *, now=None) -> list[Check]:
    """The `drive-cap` attention row: fail while the cap is blocking.

    No row without a reading, with the cap off, while fresh starts
    remain, or while the cap holds nothing. A bad setting fails naming
    it. Otherwise one fail row names the setting, the count and the
    UTC-midnight reset, through the one wording in
    `drivestate.day_cap_attention`, so the row and the pass summary
    line never disagree. Fail (not warn) on a blocking cap, so the
    existing fail-only attention seam (`needsyou.doctor_failing`, read
    by the dashboard band and the needs-you list) carries it; the exit
    code follows the documented failing-check rule.
    """
    _ = now
    if view is None or not isinstance(view, dict):
        return []
    if "error" in view:
        return [
            Check(
                "drive-cap",
                "fail",
                f"drive.max_starts_per_day {view['error']}",
                "set drive.max_starts_per_day to 0 for no cap or a positive integer",
            )
        ]
    attention = drivestate.day_cap_attention(
        used=view.get("used"), cap=view.get("cap"), held=view.get("held", 0)
    )
    if attention is None:
        return []
    return [Check("drive-cap", "fail", attention["detail"], attention["fix"])]


#: The fix for an unreadable watchdog input: the operator's state dir.
_STARVATION_INPUT_FIX = "make the state dir usable, then run `korapy doctor` again"


def check_starvation(view: Mapping[str, object] | None) -> list[Check]:
    """The `starvation` attention row: fail while an episode is active.

    No row without a reading or while the fleet is quiet: a
    ticket-less fleet is not an incident. An active episode fails
    naming the cause and the one fix line, so the existing fail-only
    attention seam (`needsyou.doctor_failing`, read by the dashboard
    band and the needs-you list) carries it; the exit code follows the
    documented failing-check rule. An unreadable watchdog input fails
    with the loader's exact message instead.
    """
    if view is None or not isinstance(view, dict):
        return []
    if "error" in view:
        error = view["error"]
        if not isinstance(error, str) or not error:
            error = "unknown starvation reading"
        return [Check("starvation", "fail", error, _STARVATION_INPUT_FIX)]
    episode = view.get("episode")
    if episode is None:
        return []
    if not isinstance(episode, dict):
        detail = "unknown starvation reading"
        return [Check("starvation", "fail", detail, _STARVATION_INPUT_FIX)]
    detail = episode.get("detail")
    fix = episode.get("fix")
    if not isinstance(detail, str) or not detail:
        detail = "unknown starvation reading"
    if not isinstance(fix, str) or not fix:
        fix = _STARVATION_INPUT_FIX
    return [Check("starvation", "fail", detail, fix)]


#: The fix for a project starved of its read share: the operator's
#: levers are a bigger pass allowance, a bigger project weight, a
#: bigger bucket, or a faster bucket refill.
_READ_STARVATION_FIX = (
    "raise drive.rest_max_calls, the project's [resources] weight, "
    "github.bucket_capacity, or github.refill_per_min, "
    "then run `korapy drive` again"
)


#: The fix for passes ended early at the shared bucket: the
#: operator's levers are a bigger bucket or a faster refill (the
#: same levers, because the whole pass shares one bucket).
_PACER_STARVATION_FIX = (
    "raise github.bucket_capacity or github.refill_per_min, then run `korapy drive` again"
)


def check_pacer_starvation(view: Mapping[str, object] | None) -> list[Check]:
    """The `pacer-starvation` attention row: fail while the bucket stalls.

    No row without a reading or while every pass syncs within the
    bucket. Passes ended early at the shared bucket's loop reserve
    for at least the record's consecutive-pass threshold fail naming
    the count, so the existing fail-only attention seam
    (`needsyou.doctor_failing`, read by the dashboard band and the
    needs-you list) carries it; the exit code follows the
    documented failing-check rule. An unreadable record fails with
    the loader's exact message instead. This is the row feeds #1100.
    """
    if view is None or not isinstance(view, dict):
        return []
    if "error" in view:
        error = view["error"]
        if not isinstance(error, str) or not error:
            error = "unknown pacer-starvation reading"
        return [Check("pacer-starvation", "fail", error, _PACER_STARVATION_FIX)]
    passes = view.get("passes")
    if isinstance(passes, bool) or not isinstance(passes, int) or passes < 1:
        return [
            Check(
                "pacer-starvation",
                "fail",
                "unknown pacer-starvation reading",
                _PACER_STARVATION_FIX,
            )
        ]
    starved = view.get("starved")
    if not isinstance(starved, dict):
        return [
            Check(
                "pacer-starvation",
                "fail",
                "unknown pacer-starvation reading",
                _PACER_STARVATION_FIX,
            )
        ]
    entry = starved.get("pacer")
    if entry is None:
        return []
    if not isinstance(entry, dict):
        return [
            Check(
                "pacer-starvation",
                "fail",
                "unknown pacer-starvation reading",
                _PACER_STARVATION_FIX,
            )
        ]
    consecutive = entry.get("consecutive")
    if isinstance(consecutive, bool) or not isinstance(consecutive, int):
        return [
            Check(
                "pacer-starvation",
                "fail",
                "unknown pacer-starvation reading",
                _PACER_STARVATION_FIX,
            )
        ]
    if consecutive < passes:
        return []
    return [
        Check(
            "pacer-starvation",
            "fail",
            "passes ended early at the shared GitHub bucket "
            f"{consecutive} consecutive passes; "
            "later steps starve until the bucket fits a pass",
            _PACER_STARVATION_FIX,
        )
    ]


def check_read_starvation(view: Mapping[str, object] | None) -> list[Check]:
    """The `read-starvation` attention rows: fail while a project starves.

    No row without a reading or while every project syncs within its
    share. A project starved of GitHub reads for at least the
    record's consecutive-pass threshold fails naming the project, the
    count and the carried repos, so the existing fail-only attention
    seam (`needsyou.doctor_failing`, read by the dashboard band and
    the needs-you list) carries it; the exit code follows the
    documented failing-check rule. An unreadable record fails with
    the loader's exact message instead.
    """
    if view is None or not isinstance(view, dict):
        return []
    if "error" in view:
        error = view["error"]
        if not isinstance(error, str) or not error:
            error = "unknown read-starvation reading"
        return [Check("read-starvation", "fail", error, _STARVATION_INPUT_FIX)]
    passes = view.get("passes")
    if isinstance(passes, bool) or not isinstance(passes, int) or passes < 1:
        return [
            Check(
                "read-starvation",
                "fail",
                "unknown read-starvation reading",
                _STARVATION_INPUT_FIX,
            )
        ]
    starved = view.get("starved")
    if not isinstance(starved, dict):
        return [
            Check(
                "read-starvation",
                "fail",
                "unknown read-starvation reading",
                _STARVATION_INPUT_FIX,
            )
        ]
    rows = []
    for name in sorted(starved):
        entry = starved[name]
        if not isinstance(entry, dict):
            return [
                Check(
                    "read-starvation",
                    "fail",
                    "unknown read-starvation reading",
                    _STARVATION_INPUT_FIX,
                )
            ]
        consecutive = entry.get("consecutive")
        if isinstance(consecutive, bool) or not isinstance(consecutive, int):
            return [
                Check(
                    "read-starvation",
                    "fail",
                    "unknown read-starvation reading",
                    _STARVATION_INPUT_FIX,
                )
            ]
        if consecutive < passes:
            continue
        repos = entry.get("repos")
        if isinstance(repos, bool) or not isinstance(repos, int) or repos < 0:
            return [
                Check(
                    "read-starvation",
                    "fail",
                    "unknown read-starvation reading",
                    _STARVATION_INPUT_FIX,
                )
            ]
        noun = "repo" if repos == 1 else "repos"
        rows.append(
            Check(
                "read-starvation",
                "fail",
                f"project {name} starved of GitHub reads "
                f"{consecutive} consecutive passes "
                f"({repos} {noun} carry over)",
                _READ_STARVATION_FIX,
            )
        )
    return rows


#: The managed-holder namespace the dispatch loop mints. Mirrors
#: `drive.MANAGED_PREFIX` (the loop owns that namespace; this module
#: sits below it, so the value is repeated here and a test pins the
#: copies, the way `sync.RESERVED_AGENT_PREFIXES` does).
MANAGED_AGENT_PREFIX = "drive-"

#: How many stalled tickets one `worker-stalled` row names before counting the rest.
_SHOWN_STALLED = 5


def _is_managed_holder(holder) -> bool:
    """Whether `holder` names an id the dispatch loop minted. Pure.

    Mirrors `drive.is_managed_agent` over the mirrored prefix above:
    only the prefix decides, never the rest of the id.
    """
    return isinstance(holder, str) and holder.startswith(MANAGED_AGENT_PREFIX)


def load_worker_stalled_pulls(
    open_store, tracker_factory, *, max_age_s, now, pulls_max_calls=None
) -> frozenset | None:
    """Ticket keys holding an open linked pull, or None when unknown.

    One open-only ``pulls_index`` listing per repo holding an open
    managed claim past ``max_age_s`` (through
    ``boardsweep.claimed_window_or_default``), filed by linked ticket,
    so the `worker-stalled` row skips the cards that read In review.
    A missing seam reads as unknown, like every production gathering
    that degrades to report data. Any store, tracker or listing
    failure reads the whole listing as unknown (None), so the row
    lists every card, as today; a repo no tracker knows reads as
    holding no pulls, the way the pass treats it. Only production
    calls this; tests inject `Env.worker_stalled_pulls` directly.
    """
    window = boardsweep.claimed_window_or_default(max_age_s)
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return None
    if open_store is None or tracker_factory is None:
        return None
    if pulls_max_calls is None:
        try:
            pulls_max_calls = settings.load(root=None)["drive.pulls_max_calls"]
        except settings.SettingsError:
            pulls_max_calls = sync.DEFAULT_PULLS_MAX_CALLS
    try:
        with open_store() as handle:
            repos = set()
            for item in handle.items(state="open"):
                claim = handle.claim_of(item.repo, item.number)
                if claim is None or not _is_managed_holder(claim.agent):
                    continue
                claimed_at = claim.claimed_at
                if (
                    isinstance(claimed_at, bool)
                    or not isinstance(claimed_at, (int, float))
                    or now - claimed_at <= window
                ):
                    continue
                repos.add(item.repo)
    except Exception:
        return None
    found = set()
    for repo in sorted(repos):
        try:
            tracker = tracker_factory(repo)
        except KeyError:
            continue
        except Exception:
            return None
        try:
            index = tracker.pulls_index(repo, pulls_max_calls)
        except Exception:
            return None
        if not getattr(index, "complete", False):
            return None
        for number, linked in (getattr(index, "by_issue", None) or {}).items():
            if any(
                getattr(pull, "kind", "pr") == "pr" and getattr(pull, "state", "") == "open"
                for pull in linked or ()
            ):
                found.add((repo, number))
    return frozenset(found)


def check_worker_stalled(
    open_store,
    registry_rows,
    *,
    max_age_s,
    now,
    repo_maps=None,
    pulls=None,
    hold_label=None,
    hold_labels=None,
) -> list[Check]:
    """The `worker-stalled` attention row: claimed work with no live agent. Pure reads.

    No row without a store seam. A store read that fails fails the row,
    like the board rows. Otherwise one warn row names the open claimed
    tickets in the worker stage (a managed holder whose ticket's newest
    entry is not a reviewer, so reviewer rounds never land here) with no
    live registry entry, claimed longer than `max_age_s` ago, each with
    its last run's terminal state (the newest finished outcome, `no
    finished run` when the run never recorded one, or `no registry
    entry` when the ticket names no entry at all), or one ok row when
    nothing qualifies. `repo_maps` is the per-project short-to-tracker
    maps the store join reads through (None reads the raw spelling, as
    before): a registry ticket the maps do not know never matches a
    store row. `pulls` holds the ``(repo, number)`` ticket keys with
    an open pull request, or None when the listing is unknown:
    unknown lists the card anyway, the way callers without a pulls
    listing read today. A card with an open pull is In review, never
    stalled. `hold_label` names the label that holds a ticket for the
    maintainer (None keeps the row as today): a held card is never
    stalled. `hold_labels` maps tracker repos to their own label and
    wins over `hold_label` per row (None keeps the single-label read
    above); a repo mapped to None disagrees across its entries, so
    its cards never warn, like the loop keeping such claims.
    An unreadable `max_age_s` reads as the claimed default through
    `boardsweep.claimed_window_or_default`, the one normalization
    every stale-claim reader shares. Liveness reads from the registry:
    a dead unit stops
    heartbeating, so its entry leaves `live` and the row fires.
    Warn-only, so the row never flips the exit code on its own.
    """

    def store_key(entry):
        ticket = registry.ticket_of(entry)
        project = (entry.get("ticket") or {}).get("project") or None
        if repo_maps is None or ticket is None:
            return ticket
        return repomaps.project_tracker_key(project, ticket, repo_maps)

    max_age_s = boardsweep.claimed_window_or_default(max_age_s)
    if open_store is None:
        return []
    fail = "make the state dir usable, then run `korapy doctor` again"
    try:
        with open_store() as handle:
            claimed_rows = []
            for item in handle.items(state="open"):
                claim = handle.claim_of(item.repo, item.number)
                if claim is None or not claim.agent:
                    continue
                claimed_rows.append(
                    (
                        item.repo,
                        item.number,
                        claim.agent,
                        claim.claimed_at,
                        list(item.labels or ()),
                    )
                )
    except Exception as err:
        return [Check("worker-stalled", "fail", f"cannot read the board store: {err}", fail)]
    live = set()
    newest = {}
    for entry, state in registry_rows or ():
        if not isinstance(entry, Mapping):
            continue
        key = store_key(entry)
        if key is None:
            continue
        if state == registry.LIVE:
            live.add(key)
        try:
            end = entry.get("ended_at") or entry.get("last_seen") or 0
        except AttributeError:
            continue
        prior = newest.get(key)
        if prior is None or end > prior[0]:
            newest[key] = (end, entry.get("role") or "", entry.get("outcome"))
    rows = []
    for repo, number, holder, claimed_at, labels in claimed_rows:
        info = newest.get((repo, number))
        if info is None:
            terminal: str | None = "no registry entry"
            review_round = False
        elif info[1] == reviewrecord.REVIEWER_ROLE:
            terminal = None
            review_round = True
        elif info[2]:
            terminal = f"last run {info[2]}"
            review_round = False
        else:
            terminal = "no finished run"
            review_round = False
        rows.append(
            {
                "repo": repo,
                "number": number,
                "claimed_at": claimed_at,
                "agent": holder,
                "labels": labels,
                "last_event": terminal or "",
                "review_round": review_round,
            }
        )
    if hold_labels is not None:
        kept = []
        for row in rows:
            label = hold_labels.get(row["repo"], hold_label)
            if label is None:
                continue
            if hold.labels_held(row["labels"], label):
                continue
            kept.append(row)
        rows = kept
        hold_label = None
    stalled = [
        ((item.repo, item.number), item.age_s, item.last_event)
        for item in boardsweep.stale_claimed(
            rows,
            live=live,
            pulls=pulls,
            hold_label=hold_label,
            managed_prefix=MANAGED_AGENT_PREFIX,
            now=now,
            max_age_s=max_age_s,
        )
    ]
    if not stalled:
        return [
            Check(
                "worker-stalled",
                "ok",
                "no claimed worker ticket sits without a live agent",
                "",
            )
        ]
    stalled.sort()
    shown = "; ".join(
        f"{repo}#{number} ({_format_span(age)} ago, {terminal})"
        for (repo, number), age, terminal in stalled[:_SHOWN_STALLED]
    )
    rest = len(stalled) - _SHOWN_STALLED
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "ticket" if len(stalled) == 1 else "tickets"
    return [
        Check(
            "worker-stalled",
            "warn",
            f"{len(stalled)} claimed worker {tickets} with no live agent: {shown}{tail}",
            "read `korapy why REPO N` for each stalled ticket, then resume or release its worker",
        )
    ]


#: How many flagged tickets one `held-tickets` row names before counting the rest.
_SHOWN_HELD = 5


def check_held_tickets(label, *, max_age_s, open_store, now) -> list[Check]:
    """The `held-tickets` attention row from the store's labels.

    No row without a label reading and a store seam. A store read
    that fails fails the row, like the board rows. Otherwise one warn
    row names the held tickets carrying priority `high` or above and
    the tickets idle past `max_age_s`, through the one derivation in
    `hold` (idle time stands in for held time: the store records no
    hold start), or one ok row when nothing qualifies. Warn-only, so
    the row never flips the exit code on its own.
    """
    if label is None or open_store is None:
        return []
    try:
        with open_store() as handle:
            rows = [
                {
                    "repo": item.repo,
                    "number": item.number,
                    "labels": list(item.labels or []),
                    "priority": item.priority if isinstance(item.priority, str) else "",
                    "extra": dict(item.extra) if isinstance(item.extra, dict) else {},
                    "tracker_updated_at": item.tracker_updated_at,
                }
                for item in handle.items(state="open")
            ]
    except Exception as err:
        return [
            Check(
                "held-tickets",
                "fail",
                f"cannot read the board store: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    flagged = hold.attention(rows, hold_label=label, max_age_s=max_age_s, now=now)
    if not flagged:
        return [Check("held-tickets", "ok", "no held high-priority or long-held tickets", "")]
    shown = "; ".join(f"{found['ref']} ({found['reason']})" for found in flagged[:_SHOWN_HELD])
    rest = len(flagged) - _SHOWN_HELD
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "ticket" if len(flagged) == 1 else "tickets"
    return [
        Check(
            "held-tickets",
            "warn",
            f"{len(flagged)} held {tickets} need attention: {shown}{tail}",
            "review each held ticket, then drop the hold label or close it",
        )
    ]


#: How many stranded tickets one `held-transient` row names before counting the rest.
_SHOWN_STRANDED = 5


def stranded_notes(journal_tail) -> dict:
    """`{ref: waiting note}` for tickets with a transient refusal note. Pure.

    Reads the recent journal tail through the one transient classifier
    in `starve`: a waiting event carries its note, a skip event with a
    transient gate or launch refusal reads through the classifier. The
    latest note per ticket wins. Non-dict rows and rows without a
    ticket read as nothing, the way the pass view skips corrupt lines.
    """
    found: dict = {}
    for row in journal_tail or ():
        if not isinstance(row, dict):
            continue
        ref = row.get("ticket")
        if not isinstance(ref, str) or not ref:
            continue
        event = row.get("event")
        if event == "waiting" and isinstance(row.get("reason"), str) and row["reason"]:
            found[ref] = row["reason"]
        elif event == "skip":
            note = starve.transient_note(row.get("code"), row.get("reason"))
            if note is not None:
                found[ref] = note
    return found


def check_held_transient(held_label, open_store, journal_tail) -> list[Check]:
    """The `held-transient` attention row: held tickets stranded on a wait. Pure reads.

    A held ticket whose recent journal carries a transient refusal note
    (a cap, share, quota or pacer refusal that clears by itself) is
    stranded: the slot frees on its own, but the hold label keeps the
    loop from retrying it. No row without a label reading, a store seam
    and a journal tail. A store read that fails fails the row, like the
    board rows. Otherwise one warn row names the stranded tickets and
    their notes, or one ok row when nothing is stranded. Warn-only, so
    the row never flips the exit code on its own.
    """
    if held_label is None or open_store is None or journal_tail is None:
        return []
    try:
        with open_store() as handle:
            held = sorted(
                {
                    f"{item.repo}#{item.number}"
                    for item in handle.items(state="open")
                    if isinstance(item.labels, (list, tuple)) and held_label in item.labels
                }
            )
    except Exception as err:
        return [
            Check(
                "held-transient",
                "fail",
                f"cannot read the board store: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    notes = stranded_notes(journal_tail)
    stranded = [(ref, notes[ref]) for ref in held if ref in notes]
    if not stranded:
        return [
            Check("held-transient", "ok", "no held tickets stranded on a transient refusal", "")
        ]
    shown = "; ".join(f"{ref} ({note})" for ref, note in stranded[:_SHOWN_STRANDED])
    rest = len(stranded) - _SHOWN_STRANDED
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "ticket" if len(stranded) == 1 else "tickets"
    return [
        Check(
            "held-transient",
            "warn",
            f"{len(stranded)} held {tickets} look stranded on a transient refusal: {shown}{tail}",
            "remove the hold label so the next pass retries them; the refusal clears by itself",
        )
    ]


#: How many duplicate groups one `backfill-duplicates` row names before counting the rest.
_SHOWN_BACKFILL_GROUPS = 3


def check_backfill_duplicates(open_store, *, hold_label) -> list[Check]:
    """The `backfill-duplicates` attention row from the store's open tickets.

    No row without a label reading and a store seam. A store read
    that fails fails the row, like the board rows. Otherwise one warn
    row per duplicate group holding a held ticket back (same title
    and body as another open ticket, so the backfill never releases
    it), or one ok row when no held ticket is duplicated. Warn-only,
    so the row never flips the exit code on its own.
    """
    if hold_label is None or open_store is None:
        return []
    try:
        with open_store() as handle:
            rows: list[dict[str, Any]] = [
                {
                    "repo": item.repo,
                    "number": item.number,
                    "labels": list(item.labels or []),
                    "title": item.title if isinstance(item.title, str) else "",
                    "body": item.body if isinstance(item.body, str) else "",
                }
                for item in handle.items(state="open")
            ]
    except Exception as err:
        return [
            Check(
                "backfill-duplicates",
                "fail",
                f"cannot read the board store: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    held_refs = {f"{row['repo']}#{row['number']}" for row in rows if hold_label in row["labels"]}
    if not held_refs:
        return [Check("backfill-duplicates", "ok", "no held tickets to duplicate", "")]
    keys = [
        backfill.OpenTicket(
            repo=row["repo"],
            number=row["number"],
            title=row["title"],
            body_hash=backfill.body_hash(row["body"]),
        )
        for row in rows
    ]
    groups = [
        group
        for group in backfill.duplicate_groups(keys)
        if any(ref in held_refs for ref in group.refs)
    ]
    if not groups:
        return [
            Check("backfill-duplicates", "ok", "no duplicate groups hold a held ticket back", "")
        ]
    shown = "; ".join(
        f"{group.key[0]!r} ({len(group.refs)} open: {', '.join(group.refs[:3])})"
        for group in groups[:_SHOWN_BACKFILL_GROUPS]
    )
    rest = len(groups) - _SHOWN_BACKFILL_GROUPS
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "group" if len(groups) == 1 else "groups"
    return [
        Check(
            "backfill-duplicates",
            "warn",
            f"{len(groups)} duplicate {tickets} hold a held ticket back: {shown}{tail}",
            "close or retitle the duplicates, then the backfill can release the survivor",
        )
    ]


#: How many conflicting tickets one `priority-labels` row names before counting the rest.
_SHOWN_PRIORITY_CONFLICTS = 5


def _priority_conflict_detail(row) -> str:
    """The detail naming one ticket whose bare `low` label loses. Pure.

    The class comes through the one resolver in `tracker` over the
    same labels, label rank and board rank every production reader
    resolves, so the detail cites the class the ticket really reads.
    """
    resolved = tracker.priority_class(row["labels"], row["priority"], row["extra"])
    extra = row["extra"] if isinstance(row["extra"], dict) else {}
    board_rank = extra.get("priority")
    if isinstance(board_rank, str) and board_rank:
        return (
            f"{row['repo']}#{row['number']} sets a board rank "
            f"'{board_rank}' over a bare 'low' (resolves to '{resolved}')"
        )
    return (
        f"{row['repo']}#{row['number']} carries both "
        f"'priority:{row['priority']}' and 'low' (resolves to '{resolved}')"
    )


def check_priority_labels(open_store) -> list[Check]:
    """The `priority-labels` attention row from the store's open tickets.

    No row without a store seam. A store read that fails fails the
    row, like the board rows. Otherwise one warn row names the open
    tickets whose bare `low` label loses: a different `priority:*`
    label names the class, or a board rank in `extra` overrides it
    (both win through the one class resolver in `tracker`, so the
    bare label can never release them), or one ok row when no bare
    `low` label loses. Warn-only, so the row never flips the exit
    code on its own.
    """
    if open_store is None:
        return []
    try:
        with open_store() as handle:
            rows = [
                {
                    "repo": item.repo,
                    "number": item.number,
                    "labels": list(item.labels or []),
                    "priority": item.priority if isinstance(item.priority, str) else "",
                    "extra": item.extra if isinstance(item.extra, dict) else {},
                }
                for item in handle.items(state="open")
            ]
    except Exception as err:
        return [
            Check(
                "priority-labels",
                "fail",
                f"cannot read the board store: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    conflicts = sorted(
        _priority_conflict_detail(row)
        for row in rows
        if "low" in row["labels"]
        and tracker.priority_class(row["labels"], row["priority"], row["extra"]) not in ("", "low")
    )
    if not conflicts:
        return [Check("priority-labels", "ok", "no conflicting priority labels", "")]
    shown = "; ".join(conflicts[:_SHOWN_PRIORITY_CONFLICTS])
    rest = len(conflicts) - _SHOWN_PRIORITY_CONFLICTS
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "ticket" if len(conflicts) == 1 else "tickets"
    return [
        Check(
            "priority-labels",
            "warn",
            f"{len(conflicts)} conflicting {tickets} carry a bare 'low' label "
            f"that loses: {shown}{tail}",
            "remove the bare 'low' label where a 'priority:*' label or board rank names the class",
        )
    ]


#: How many consecutive zero-release backfill summaries trigger the
#: quiet warning while held tickets and free slots coexist.
BACKFILL_QUIET_PASSES = 3


def _backfill_int(value) -> int | None:
    """An int count from a journal row, or None when it is not one. Pure."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def check_backfill(view, journal_tail) -> list[Check]:
    """The `backfill` attention row: enabled or not, last pass, quiet streak.

    No view means no row. An error view fails naming it. A disabled
    backfill reads ok (held tickets wait for the maintainer). An enabled one
    reads ok naming the last pass's release count and the daily bound
    with its count, and warns when the last `BACKFILL_QUIET_PASSES`
    summaries released nothing while the latest shows held tickets
    and free slots coexisting, naming the top skip bucket with the
    `drive --plan` and `why` fix lines. Warn-only otherwise ok, so the
    row never flips the exit code on its own except for an unreadable
    reading.
    """
    if view is None:
        return []
    if not isinstance(view, dict):
        return []
    error = view.get("error")
    if error is not None:
        return [
            Check(
                "backfill",
                "fail",
                f"backfill reading unavailable: {error}",
                "fix the named backfill setting or day count, then run `korapy doctor` again",
            )
        ]
    if not view.get("enabled", False):
        return [
            Check(
                "backfill",
                "ok",
                "backfill disabled: held tickets wait for the maintainer"
                " (enable `drive.backfill.enabled` to release them into the release room)",
                "",
            )
        ]
    used = view.get("used", 0)
    cap = view.get("max_per_day", 0)
    daily = (
        f"{used}/{cap}"
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0
        else f"{used}/off"
    )
    summaries = [
        entry
        for entry in journal_tail or ()
        if isinstance(entry, dict) and entry.get("event") == backfill.SUMMARY_EVENT
    ]
    window = summaries[-BACKFILL_QUIET_PASSES:] if summaries else []
    if not window:
        return [
            Check(
                "backfill",
                "ok",
                f"backfill enabled, no pass has reported a summary yet (daily {daily})",
                "",
            )
        ]
    latest = window[-1]
    released = _backfill_int(latest.get("released"))
    held = _backfill_int(latest.get("held"))
    free = latest.get("free")
    if not isinstance(free, dict):
        free = {}
    free_any = any(
        isinstance(value, int) and not isinstance(value, bool) and value > 0
        for value in free.values()
    )
    top = latest.get("top")
    if (
        released == 0
        and all(_backfill_int(entry.get("released")) == 0 for entry in window)
        and held is not None
        and held > 0
        and free_any
    ):
        count = len(window)
        passes = "1 pass" if count == 1 else f"{count} passes"
        free_text = ",".join(f"{name}:{free[name]}" for name in sorted(free))
        return [
            Check(
                "backfill",
                "warn",
                f"backfill released nothing for the last {passes} while {held} held"
                f" tickets wait and free slots remain (free={free_text});"
                f" top skip: {top}",
                "run `korapy drive --plan` to preview the backfill verdict,"
                " then `korapy why REPO N` for a held ticket",
            )
        ]
    detail = f"backfill enabled, last pass released {released} (daily {daily})"
    skipped = latest.get("skipped")
    if released == 0 and isinstance(top, str) and top:
        count = skipped.get(top) if isinstance(skipped, dict) else None
        detail += f"; top skip: {top}" + (f" ({count})" if isinstance(count, int) else "")
    return [Check("backfill", "ok", detail, "")]


#: How many consecutive zero-release self-release summaries trigger
#: the quiet warning while waiting tickets and spare capacity coexist.
TRIAGE_RELEASE_QUIET_PASSES = 3


def check_triage_release(view, journal_tail) -> list[Check]:
    """The `triage-release` attention row: enabled or not, last pass, quiet streak.

    No view means no row. An error view fails naming it. A disabled
    self-release reads ok (needs-triage tickets wait for the
    maintainer). An enabled one reads ok naming the last pass's
    release count and the daily bound with its count, and warns when
    the last `TRIAGE_RELEASE_QUIET_PASSES` summaries released nothing
    while the latest shows waiting tickets and spare capacity
    coexisting, naming the top skip bucket with the
    `drive --plan` fix line. Warn-only otherwise ok, so the
    row never flips the exit code on its own except for an unreadable
    reading.
    """
    if view is None:
        return []
    if not isinstance(view, dict):
        return []
    error = view.get("error")
    if error is not None:
        return [
            Check(
                "triage-release",
                "fail",
                f"triage-release reading unavailable: {error}",
                "fix the named triage-release setting or day count, then run `korapy doctor` again",
            )
        ]
    if not view.get("enabled", False):
        return [
            Check(
                "triage-release",
                "ok",
                "triage-release disabled: needs-triage tickets wait for the maintainer"
                " (enable `drive.triage_release.enabled` to release them into spare capacity)",
                "",
            )
        ]
    used = view.get("used", 0)
    cap = view.get("max_per_day", 0)
    daily = (
        f"{used}/{cap}"
        if isinstance(cap, int) and not isinstance(cap, bool) and cap > 0
        else f"{used}/off"
    )
    summaries = [
        entry
        for entry in journal_tail or ()
        if isinstance(entry, dict) and entry.get("event") == triagerelease.SUMMARY_EVENT
    ]
    window = summaries[-TRIAGE_RELEASE_QUIET_PASSES:] if summaries else []
    if not window:
        return [
            Check(
                "triage-release",
                "ok",
                f"triage-release enabled, no pass has reported a summary yet (daily {daily})",
                "",
            )
        ]
    latest = window[-1]
    released = _backfill_int(latest.get("released"))
    waiting = _backfill_int(latest.get("waiting"))
    live = _backfill_int(latest.get("live"))
    below = _backfill_int(latest.get("below"))
    host_cap = _backfill_int(latest.get("host_cap"))
    spare = (
        live is not None
        and below is not None
        and live >= 0
        and live < below
        and (host_cap is None or host_cap < 0 or live < host_cap)
    )
    top = latest.get("top")
    if (
        released == 0
        and all(_backfill_int(entry.get("released")) == 0 for entry in window)
        and waiting is not None
        and waiting > 0
        and spare
    ):
        count = len(window)
        passes = "1 pass" if count == 1 else f"{count} passes"
        return [
            Check(
                "triage-release",
                "warn",
                f"triage-release released nothing for the last {passes} while {waiting} "
                f"waiting tickets wait and spare capacity remains (live={live} below={below});"
                f" top skip: {top}",
                "run `korapy drive --plan` to preview the triage-release verdict",
            )
        ]
    detail = f"triage-release enabled, last pass released {released} (daily {daily})"
    skipped = latest.get("skipped")
    if released == 0 and isinstance(top, str) and top:
        count = skipped.get(top) if isinstance(skipped, dict) else None
        detail += f"; top skip: {top}" + (f" ({count})" if isinstance(count, int) else "")
    return [Check("triage-release", "ok", detail, "")]


def _triage_release_config_for_roots(roots):
    """`(error, config)`: the self-release setup agreed across ops roots.

    Each root resolves through the one resolver
    (`triagerelease.resolve_config`, the same layers the pass reads
    per driven project), so the report never drifts off the pass: a
    mislayered key or an unloadable project file is an error naming
    it, and roots that disagree are an error naming them, since the
    pass refuses both with exit 4. No roots reads the host layer
    alone, like the pass with no driven project.
    """
    configs = {}
    for root in roots or ():
        try:
            configs[root] = triagerelease.resolve_config(root=root)
        except (
            triagerelease.TriageReleaseError,
            settings.SettingsError,
            paths.PathError,
        ) as err:
            return str(err), None
    if not configs:
        try:
            return None, triagerelease.resolve_config()
        except (
            triagerelease.TriageReleaseError,
            settings.SettingsError,
            paths.PathError,
        ) as err:
            return str(err), None
    found = set(configs.values())
    if len(found) != 1:
        return (
            "drive.triage_release settings disagree across projects "
            f"({', '.join(sorted(configs))}): set them once in the host "
            "config or give every project the same values",
            None,
        )
    return None, found.pop()


def load_triage_release_view(resolved=None, *, roots=None, day_path=None, today=None):
    """The triage-release report reading: config, today's used count and cap.

    `{"enabled", "below", "max_per_pass", "max_per_day",
    "milestones", "used", "cap", "day"}` on success,
    `{"error": ...}` when the config or the day count is unreadable,
    None when neither settings source resolved (the settings or
    project rows own that failure). `roots` is the registered ops
    roots (the production read): each resolves through the one
    resolver the pass and the plan preview share, so this row reports
    what the pass would act on. `resolved` is an already-loaded
    settings object (the test seam); a plain mapping without origins
    skips the mislayered-key check. Only the CLI calls this; tests
    inject the view directly.
    """
    if roots is not None:
        error, config = _triage_release_config_for_roots(roots)
        if error is not None:
            return {"error": error}
    elif resolved is not None:
        try:
            config = triagerelease.resolve_config(resolved)
        except triagerelease.TriageReleaseError as err:
            return {"error": str(err)}
    else:
        return None
    path = day_path if day_path is not None else drivestate.triage_release_day_path()
    day = today if today is not None else drivestate._day_string(time.time())
    try:
        used = triagerelease.read_used(path, day)
    except (triagerelease.TriageReleaseError, OSError) as err:
        return {"error": f"triage-release day count {path} is unreadable: {err}"}
    return {
        "enabled": config.enabled,
        "below": config.below,
        "max_per_pass": config.max_per_pass,
        "max_per_day": config.max_per_day,
        "milestones": list(config.milestones),
        "used": used,
        "cap": config.max_per_day,
        "day": day,
    }


def _backfill_config_for_roots(roots):
    """`(error, config)`: the backfill setup agreed across ops roots.

    Each root resolves through the one resolver
    (`backfill.resolve_config`, the same layers the pass reads per
    driven project), so the report never drifts off the pass: a
    mislayered key or an unloadable project file is an error naming
    it, and roots that disagree are an error naming them, since the
    pass refuses both with exit 4. No roots reads the host layer
    alone, like the pass with no driven project.
    """
    configs = {}
    for root in roots or ():
        try:
            configs[root] = backfill.resolve_config(root=root)
        except (backfill.BackfillError, settings.SettingsError, paths.PathError) as err:
            return str(err), None
    if not configs:
        try:
            return None, backfill.resolve_config()
        except (backfill.BackfillError, settings.SettingsError, paths.PathError) as err:
            return str(err), None
    found = set(configs.values())
    if len(found) != 1:
        return (
            "drive.backfill settings disagree across projects "
            f"({', '.join(sorted(configs))}): set them once in the host "
            "config or give every project the same values",
            None,
        )
    return None, found.pop()


def load_backfill_view(resolved=None, *, roots=None, day_path=None, today=None):
    """The backfill report reading: config, today's used count and cap.

    `{"enabled", "min_free_slots", "max_per_pass", "max_per_day",
    "classes", "require_green", "used", "cap", "day"}` on success,
    `{"error": ...}` when the config or the day count is unreadable,
    None when neither settings source resolved (the settings or
    project rows own that failure). `roots` is the registered ops
    roots (the production read): each resolves through the one
    resolver the pass and `why` share, so this row reports what the
    pass would act on. `resolved` is an already-loaded settings object
    (the test seam); a plain mapping without origins skips the
    mislayered-key check. Only the CLI calls this; tests inject the
    view directly.
    """
    if roots is not None:
        error, config = _backfill_config_for_roots(roots)
        if error is not None:
            return {"error": error}
    elif resolved is not None:
        try:
            config = backfill.resolve_config(resolved)
        except backfill.BackfillError as err:
            return {"error": str(err)}
    else:
        return None
    path = day_path if day_path is not None else drivestate.backfill_day_path()
    day = today if today is not None else drivestate._day_string(time.time())
    try:
        used = backfill.read_used(path, day)
    except (backfill.BackfillError, OSError) as err:
        return {"error": f"backfill day count {path} is unreadable: {err}"}
    return {
        "enabled": config.enabled,
        "min_free_slots": config.min_free_slots,
        "max_per_pass": config.max_per_pass,
        "max_per_day": config.max_per_day,
        "classes": list(config.classes),
        "require_green": config.require_green,
        "used": used,
        "cap": config.max_per_day,
        "day": day,
    }


#: How many flagged tickets one `ticket-lint` row names before counting the rest.
_SHOWN_TICKET_LINT = 5

#: The lint rules the doctor row runs: bare refs, dependency wording
#: and loop pickup. R1 stays out (its findings would print private
#: data into a health report) and R4 stays out (it is for drafts).
_TICKET_LINT_RULES = ("R2", "R3", "R5")


def check_ticket_lint(open_store) -> list[Check]:
    """The `ticket-lint` attention row from the store's open tickets.

    No row without a store seam. Otherwise one warn row names the open
    tickets failing the R2/R3/R5 ticket checks (count and the first few
    numbers, with the exact fix line), or one ok row when nothing
    qualifies. Kinds resolve from the store's own issue and pull rows,
    so the row costs no GitHub calls. Advisory, never an error: even an
    unreadable store only warns, so the row never flips the exit code.
    """
    if open_store is None:
        return []
    try:
        with open_store() as handle:
            kinds = {}
            for row in handle.items():
                kinds.setdefault((row.repo, row.number), getattr(row, "kind", "issue") or "issue")
            try:
                pulls = handle.poll_snapshot()
            except Exception:  # noqa: BLE001 - without pulls every ref reads as missing
                pulls = ()
            for pull in pulls or ():
                if getattr(pull, "kind", "") == "pr":
                    kinds.setdefault((pull.repo, pull.number), "pr")
            lookup = ticketlint.kinds_tracker(kinds)
            flagged = []
            for row in handle.items(state="open"):
                if getattr(row, "kind", "issue") != "issue":
                    continue
                extra = row.extra if isinstance(row.extra, dict) else {}
                found = ticketlint.lint(
                    row.body or "",
                    repo=row.repo,
                    labels=tuple(row.labels or ()),
                    priority=row.priority if isinstance(row.priority, str) else "",
                    milestone=ordering.milestone_title(extra),
                    tracker=lookup,
                    rules=_TICKET_LINT_RULES,
                )
                # R3 lists every wording so the author confirms it: a proper
                # `Depends on:` line always reports "declares a dependency".
                # That confirmation is not a failure the row should chase,
                # so a pure-confirmation R3 never flags the ticket. The
                # question goes to the structured check, never the
                # finding's English detail, so a rewording cannot re-flag
                # every properly-declared ticket.
                body = row.body or ""
                found = [
                    item
                    for item in found
                    if not (item.rule == "R3" and not ticketlint.r3_has_undeclared(body))
                ]
                if found:
                    flagged.append((row.repo, row.number))
    except Exception as err:
        return [
            Check(
                "ticket-lint",
                "warn",
                f"cannot assess the open tickets: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    flagged.sort()
    if not flagged:
        return [Check("ticket-lint", "ok", "no open tickets fail the ticket lint (R2/R3/R5)", "")]
    shown = "; ".join(f"{repo}#{number}" for repo, number in flagged[:_SHOWN_TICKET_LINT])
    rest = len(flagged) - _SHOWN_TICKET_LINT
    tail = f" and {rest} more" if rest > 0 else ""
    tickets = "ticket" if len(flagged) == 1 else "tickets"
    return [
        Check(
            "ticket-lint",
            "warn",
            f"{len(flagged)} open {tickets} fail the ticket lint (R2/R3/R5): {shown}{tail}",
            "run `korapy ticket lint --repo REPO N` for each listed ticket",
        )
    ]


#: The `outbox` row warns when the queued writes reach this count: a
#: burst that large never drains in one mirror pass, so the mirror is
#: stalled or the tracker is refusing writes.
OUTBOX_WARN_COUNT = 10

#: The `outbox` row warns when the oldest queued write is older than
#: this many seconds: the mirror drains every pass, so anything older
#: survived several passes and the backlog is the early signal of a
#: stuck mirror (the variant flip refuses only once it is unavoidable).
OUTBOX_WARN_AGE_S = 3600

#: How many backed-up repos one `outbox` row names before counting the rest.
_SHOWN_OUTBOX = 5


def check_outbox(open_store, *, now) -> list[Check]:
    """The `outbox` attention row from the store's queued writes.

    No row without a store seam. A store read that fails fails the
    row, like the board rows. A drained outbox reads ok, and so do a
    few fresh writes: one pass may simply not have mirrored yet. A
    backlog warns naming the repos: the count reached
    `OUTBOX_WARN_COUNT`, or the oldest write is older than
    `OUTBOX_WARN_AGE_S` and survived several mirror passes. Warn-only,
    so the row never flips the exit code on its own: it surfaces the
    stall before a variant flip refuses with a fail.
    """
    if open_store is None:
        return []
    try:
        with open_store() as handle:
            rows = handle.queued_writes()
    except Exception as err:
        return [
            Check(
                "outbox",
                "fail",
                f"cannot read the board store: {err}",
                "make the state dir usable, then run `korapy doctor` again",
            )
        ]
    if not rows:
        return [Check("outbox", "ok", "the outbox is drained", "")]
    count = len(rows)
    oldest = max(now - row.created_at for row in rows)
    if count < OUTBOX_WARN_COUNT and oldest <= OUTBOX_WARN_AGE_S:
        writes = "write" if count == 1 else "writes"
        return [
            Check(
                "outbox",
                "ok",
                f"the outbox holds {count} queued {writes}, oldest {quotacli.format_age(oldest)}",
                "",
            )
        ]
    repos = sorted({row.repo for row in rows})
    shown = ", ".join(repos[:_SHOWN_OUTBOX])
    rest = len(repos) - _SHOWN_OUTBOX
    tail = f" and {rest} more" if rest > 0 else ""
    writes = "write" if count == 1 else "writes"
    reasons = []
    if count >= OUTBOX_WARN_COUNT:
        reasons.append(f"{count} queued writes reach the {OUTBOX_WARN_COUNT}-write warning mark")
    if oldest > OUTBOX_WARN_AGE_S:
        reasons.append(
            f"the oldest write is {quotacli.format_age(oldest)} old"
            f" (past the {quotacli.format_age(OUTBOX_WARN_AGE_S)} warning window)"
        )
    return [
        Check(
            "outbox",
            "warn",
            f"the outbox holds {count} queued {writes} ({shown}{tail}): " + "; ".join(reasons),
            "run `korapy sync --push` to drain the outbox, then run `korapy doctor` again",
        )
    ]


def _check_github_transport(value: str | None) -> list[Check]:
    """The GitHub transport row: which runner the loop's reads use.

    No row without a reading. Any other value reads as the stdlib
    transport (the setting only allows the two spellings, so an
    unexpected one is a caller bug, never a second fallback): the row
    names what the loop runs, the way the profile rows name what the
    launcher runs.
    """
    if value is None:
        return []
    if value == "gh":
        return [
            Check(
                "github-transport",
                "ok",
                "GitHub reads run through the gh subprocess (github.transport=gh)",
                "",
            )
        ]
    return [
        Check(
            "github-transport",
            "ok",
            "GitHub reads run through the stdlib HTTPS transport (keep-alive, conditional)",
            "",
        )
    ]


def _measured_calls(bucket: Mapping[str, object] | None) -> float | None:
    """Calls the provider really served for one budget bucket, or None.

    The reported limit minus the reported remaining: conditional
    reads the provider answers from the request's own cache key cost
    it nothing, so this measured spend sits below what the bucket
    metered whenever revalidation carries the pass. Anything
    unusable (no bucket, non-numeric halves) reads as unknown, never
    as zero.
    """
    if not isinstance(bucket, Mapping):
        return None
    remaining = bucket.get("remaining")
    limit = bucket.get("limit")
    if (
        isinstance(remaining, bool)
        or not isinstance(remaining, (int, float))
        or isinstance(limit, bool)
        or not isinstance(limit, (int, float))
    ):
        return None
    return float(limit) - float(remaining)


def check_github_charges(
    charged_view: Mapping[str, object] | None,
    budget_view: Mapping[str, object] | None,
) -> list[Check]:
    """The `github-charges` row: bucket-charged vs provider-measured calls.

    No row when neither half has a reading: a host that never paced
    a call and never recorded a budget carries no split. Otherwise
    ok, naming the cumulative points the bucket metered per resource
    against the calls the provider's own rate-limit numbers prove
    (limit minus remaining per bucket). A 304-heavy pass shows the
    split the discount exists for: charged near the reduced cost
    while measured sits far below a full point per call. Either half
    reads as unknown while its file is missing, so a fresh host
    reports a half split instead of failing.
    """
    if charged_view is None and budget_view is None:
        return []
    buckets = budget_view.get("buckets") if isinstance(budget_view, Mapping) else None
    if not isinstance(buckets, Mapping):
        buckets = {}
    charged = charged_view if isinstance(charged_view, Mapping) else {}
    parts = []
    for resource, bucket_name in (("core", "rest"), ("graphql", "graphql")):
        metered = charged.get(resource)
        if isinstance(metered, bool) or not isinstance(metered, (int, float)):
            metered_text = "unknown"
        else:
            metered_text = f"{float(metered):g}"
        measured = _measured_calls(buckets.get(bucket_name))
        measured_text = f"{measured:g}" if measured is not None else "unknown"
        parts.append(f"{metered_text} {resource} vs {measured_text} measured")
    return [
        Check(
            "github-charges",
            "ok",
            "github bucket charged " + ", ".join(parts),
            "",
        )
    ]


def _check_merge_setup(setup: mergesetup.MergeSetup | None) -> list[Check]:
    """The `merge-setup` row: no row without a reading, else the module's row.

    The module owns the verdict (ok only when the driver, the
    routing, rerere and zdiff3 are all active); this only renders. A
    missing driver warns rather than failing: git falls back to its
    line merge, so nothing breaks for a contributor without it.
    """
    if setup is None:
        return []
    row = mergesetup.check_row(setup)
    return [Check(row.name, row.status, row.detail, row.fix)]


def load_merge_setup() -> mergesetup.MergeSetup | None:
    """The clone's merge readings for the report, or None outside a clone.

    Only production builds it; tests inject the readings into `Env`
    directly. A directory that is not a git clone carries no row;
    every gather failure inside a clone reads as data, never a
    traceback.
    """
    try:
        cwd = os.getcwd()
    except OSError:
        return None
    return mergesetup.load(production_git, cwd, mergesetup.driver_available)


def _check_repos(sites: Sequence[repodoctor.RepoSite]) -> list[Check]:
    """The remote-dependent rows: warn without a remote, strict with one.

    No site, no row. `repodoctor` decides each row; this only renders.
    """
    return [
        Check(row.name, row.status, row.detail, row.fix) for row in repodoctor.check_sites(sites)
    ]


def _check_hub_auth(url: str | None, auth: HubAuth | None) -> list[Check]:
    """The hub-token row: no row without a configured hub or a reading."""
    if not url or auth is None:
        return []
    if auth.status == "ok":
        return [
            Check(
                "hub-token",
                "ok",
                "this host's hub token is present and owner-only",
                "",
            )
        ]
    return [
        Check(
            "hub-token",
            "fail",
            auth.detail,
            "install the token the operator minted for this host, then run `korapy doctor` again",
        )
    ]


def _check_hub(url: str | None, probe: HubProbe | None) -> list[Check]:
    """The hub row: no row without a configured hub or a reading.

    An unreachable hub warns: the outage is operational, hosts keep
    their held work, and the drive already exits 3 where it matters. A
    refused token or a version mismatch fails: both are configuration
    errors the operator must fix.
    """
    if not url or probe is None:
        return []
    if probe.status == "ok":
        return [
            Check(
                "hub",
                "ok",
                f"the hub answers at {url} (api {probe.hub_api}, schema {probe.hub_schema})",
                "",
            )
        ]
    if probe.status == "unreachable":
        return [
            Check(
                "hub",
                "warn",
                probe.detail,
                "check the hub is running and hub.url names it, then run `korapy doctor` again",
            )
        ]
    if probe.status == "unauthorized":
        return [
            Check(
                "hub",
                "fail",
                probe.detail,
                "install the token the operator minted for this host,"
                " then run `korapy doctor` again",
            )
        ]
    return [
        Check(
            "hub",
            "fail",
            probe.detail,
            "upgrade the hub and the hosts in lockstep, then run `korapy doctor` again",
        )
    ]


def _profile_references(state: ProfileState) -> list[tuple[str, str]]:
    """Every `(where, name)` a selection or default points at, in stable order."""
    refs: list[tuple[str, str]] = []
    selections = state.selections
    if selections is not None:
        if selections.default is not None:
            refs.append(("the local default", selections.default))
        for repo in sorted(selections.projects):
            refs.append((f"the local selection for project {repo!r}", selections.projects[repo]))
        for role in sorted(selections.roles):
            refs.append((f"the local selection for role {role!r}", selections.roles[role]))
        for key in sorted(selections.pins):
            refs.append((f"the pin for ticket {key}", selections.pins[key]))
        if selections.override is not None:
            refs.append(("the temporary override", selections.override.profile))
    committed = state.committed or {}
    default = committed.get("default")
    if isinstance(default, str) and default:
        refs.append(("the committed profile.default", default))
    repos = committed.get("repos")
    if isinstance(repos, dict):
        for repo in sorted(repos):
            refs.append((f"the committed [[repo]] {repo!r} profile", repos[repo]))
    roles = committed.get("roles")
    if isinstance(roles, dict):
        for role in sorted(roles):
            refs.append((f"the committed [role.{role}] profile", roles[role]))
    return refs


def _check_profile_declarations(state: ProfileState) -> list[Check]:
    """The `profiles` row: declarations validate and every reference dangles nowhere."""
    if state.error is not None:
        return [
            Check(
                "profiles",
                "fail",
                state.error,
                "fix the named declaration, then run `korapy doctor` again",
            )
        ]
    checks = []
    if state.selections_error is not None:
        checks.append(
            Check(
                "profiles",
                "fail",
                state.selections_error,
                "fix the selections file, then run `korapy doctor` again",
            )
        )
    dangling = [
        (where, name) for where, name in _profile_references(state) if name not in state.parsed
    ]
    if dangling:
        detail = "; ".join(f"{where} names undeclared profile {name!r}" for where, name in dangling)
        checks.append(
            Check(
                "profiles",
                "fail",
                detail,
                "declare [profiles.NAME] or remove the reference, then run `korapy doctor` again",
            )
        )
    if not checks:
        count = len(state.parsed)
        detail = f"{count} declared profile(s) validate" if count else "no profiles declared"
        checks.append(Check("profiles", "ok", detail, ""))
    return checks


def _check_profile_runtimes(state: ProfileState, dep_results) -> list[Check]:
    """The `profile-runtimes` rows: every referenced runtime's binary resolves.

    A missing binary fails with the install command the doctor prints but
    never runs (installing a runtime needs the maintainer's go-ahead). A
    runtime no profile references is not this check's business: the `deps`
    rows already cover it.
    """
    referenced = sorted({profile.runtime for profile in state.parsed.values()})
    if not referenced:
        return [Check("profile-runtimes", "ok", "no profile references a runtime", "")]
    by_name = {result.dep.name: result for result in dep_results}
    missing = []
    for runtime in referenced:
        result = by_name.get(runtime)
        if result is None:
            missing.append((runtime, f"no system_deps.toml probe for runtime {runtime!r}"))
        elif not result.ok:
            missing.append((runtime, result.problem or f"runtime {runtime!r} is missing"))
    if not missing:
        return [
            Check(
                "profile-runtimes",
                "ok",
                f"every referenced runtime resolves ({', '.join(referenced)})",
                "",
            )
        ]
    checks = []
    for runtime, problem in missing:
        names = sorted(name for name, profile in state.parsed.items() if profile.runtime == runtime)
        if runtime in by_name:
            fix = " ".join(deps.fixes([by_name[runtime]]))
        else:
            fix = f"add a system_deps.toml probe for runtime {runtime!r}"
        checks.append(
            Check(
                f"profile-runtimes:{runtime}",
                "fail",
                f"profile(s) {', '.join(names)} need runtime {runtime!r}: {problem}",
                fix,
            )
        )
    return checks


def _check_profile_override(state: ProfileState) -> list[Check]:
    """The `profile-override` row, only while an override stands.

    An expired override fails until `korapy profile reset --temp`
    clears it; the resolver already ignores it, so the row is the only
    thing that moves the operator to reset.
    """
    selections = state.selections
    override = selections.override if selections is not None else None
    if override is None:
        return []
    if profiles.is_expired(override, state.now):
        return [
            Check(
                "profile-override",
                "fail",
                f"the temporary override for scope {override.scope}"
                f" (profile {override.profile!r}) expired at {override.until!r}",
                "run `korapy profile reset --temp` to clear it",
            )
        ]
    return [
        Check(
            "profile-override",
            "ok",
            f"the temporary override for scope {override.scope}"
            f" (profile {override.profile!r}) runs until {override.until!r}",
            "",
        )
    ]


def _check_profile_shadows(state: ProfileState) -> list[Check]:
    """One `profiles:<name>` note per shadowed declaration, with both sources."""
    checks = []
    for name in sorted(state.shadowed):
        checks.append(
            Check(
                f"profiles:{name}",
                "warn",
                f"{name!r} is declared in both {state.shadowed[name]}"
                f" and {state.sources.get(name, 'the host config')}; the local table wins",
                "keep both (local wins) or remove one to silence this note",
            )
        )
    return checks


def _check_profile_default(state: ProfileState) -> list[Check]:
    """The `profile-default` row: a launch with no selection would fail.

    There is no shipped default, so the launch fails fast (exit 4) naming
    the fix, and the doctor fails the same way: the operator sees the
    refusal here instead of at launch time. Fails when declarations
    validate yet no layer-6 value stands: no `[profiles.default]` table,
    no local default and no committed default. A fail, never a warn: the
    launch path resolves the same way through `profiles.resolve`. With no
    profiles declared at all every launch fails, so that fails too.
    """
    if state.error is not None:
        return []
    if profiles.declared_default(state.parsed) is not None:
        return []
    selections = state.selections
    if selections is not None and selections.default is not None:
        return []
    committed = state.committed or {}
    if isinstance(committed.get("default"), str) and committed["default"]:
        return []
    if selections is None:
        return []
    if state.parsed:
        detail = (
            f"{len(state.parsed)} declared profile(s) but no default selected: "
            "a launch with no profile selection fails (exit 4)"
        )
    else:
        detail = "no profiles declared: a launch with no profile selection fails (exit 4)"
    return [Check("profile-default", "fail", detail, profiles.MISSING_DEFAULT_FIX)]


def _check_profile_models(state: ProfileState) -> list[Check]:
    """The `profile-models` warning: the default profile names no model.

    A default profile on a runtime with its own default model
    (`models.missing_default_chain`) and no `[models.default]` chain
    runs every launch and resume on the runtime's default, which may
    cost more than a chained model. A warning, never a fail: the runs
    still pass the quota gate. No declared default, a broken
    declaration, or a declared chain carries no row.
    """
    if state.error is not None:
        return []
    default = profiles.declared_default(state.parsed)
    if default is None:
        return []
    if not models.missing_default_chain(default.runtime, default.models):
        return []
    return [
        Check(
            "profile-models",
            "warn",
            f"profile {default.name!r} uses runtime {default.runtime!r} with no "
            "[models.default] chain: every launch and resume runs the "
            "runtime's own default model",
            "declare [profiles.default.models.default] with a chain, "
            'e.g. chain = ["provider-a/model-x"], then run `korapy doctor` again',
        )
    ]


def check_profiles(state: ProfileState, dep_results) -> list[Check]:
    """The profile rows: declarations, runtimes, override, default, models, shadows.

    Pure over the readings in `state`: declarations validate, every
    selection, pin, override and committed default names a declared
    profile, every referenced runtime resolves, an expired override
    fails until reset, and a missing default over declared profiles (or
    over none at all) fails naming the fix. Unknown runtime, missing
    binary, expiry and a missing default fail; a shadowed name and a
    missing default chain on a default-model runtime are notes.
    """
    if state.error is not None:
        return [
            *_check_profile_declarations(state),
            *_check_profile_override(state),
        ]
    return [
        *_check_profile_declarations(state),
        *_check_profile_runtimes(state, dep_results),
        *_check_profile_override(state),
        *_check_profile_default(state),
        *_check_profile_models(state),
        *_check_profile_shadows(state),
    ]


def run_checks(env: Env, *, now: float | None = None) -> list[Check]:
    """Every check, in report order. Pure over the seams in `env`.

    `now` is the clock the `drive-pass` staleness reads against;
    None reads the wall clock, so existing callers keep working and
    tests pin the time.
    """
    moment = time.time() if now is None else now
    return [
        *_check_deps(env.dep_results, env.deps_error),
        _check_accounts(env.account_problems),
        _check_settings(env.settings_error),
        _check_state_dirs(env.state_error),
        _check_tui_saved_copy(env.tui_saved_copy_error),
        _check_linger(env.user, env.run),
        _check_manager(env.unit_prefix, env.list_fn),
        *_check_drive_timer(env.timer_state, env.drive_unit_stale),
        *_check_drive_projects(env.project_problems, env.project_policies),
        *_check_drive_operators(env.operator_problems),
        *_check_drive_hold_labels(env.hold_label_problems),
        *check_drive_pass(
            env.pass_view,
            now=moment,
            timeout_s=drivestate.SERVICE_TIMEOUT_START_SEC,
        ),
        *check_branch_unknown(env.pass_view),
        *check_day_cap(env.day_cap_view),
        *check_starvation(env.starvation_view),
        *check_read_starvation(env.read_starvation_view),
        *check_pacer_starvation(env.pacer_starvation_view),
        *_check_area_sites(env.area_sites),
        *_check_merge_auto(env.merge_auto_sites),
        *check_freeze(env.freeze_view, env.freeze_max_age_s),
        *check_pause(env.pause_view, env.pause_max_age_s),
        *check_held_tickets(
            env.held_label,
            max_age_s=env.held_max_age_s,
            open_store=env.board_open_store,
            now=moment,
        ),
        *check_held_transient(
            env.held_label,
            env.board_open_store,
            env.journal_tail,
        ),
        *check_worker_stalled(
            env.board_open_store,
            env.registry_rows,
            max_age_s=env.worker_stalled_max_age_s,
            now=moment,
            repo_maps=env.repo_maps,
            pulls=env.worker_stalled_pulls,
            hold_label=env.held_label,
            hold_labels=env.worker_stalled_hold_labels,
        ),
        *check_backfill_duplicates(
            env.board_open_store,
            hold_label=env.held_label,
        ),
        *check_priority_labels(env.board_open_store),
        *check_backfill(env.backfill_view, env.journal_tail),
        *check_triage_release(env.triage_release_view, env.journal_tail),
        *check_ticket_lint(env.board_open_store),
        *_check_readers(env.reader_errors),
        *check_quota(env.quota_view),
        _check_registry(env.registry_rows, env.registry_error),
        *check_max_time(env.max_time_s, env.registry_rows, env.reviewer_max_time_s),
        _check_prompts(env.prompts_invalid, env.prompts_stale, env.prompts_error),
        *_check_boards(env),
        *check_outbox(env.board_open_store, now=moment),
        *_check_github_transport(env.github_transport),
        *check_github_charges(env.pacer_charged_view, env.github_budget_view),
        *_check_repos(env.repo_sites),
        *_check_merge_setup(env.merge_setup),
        *_check_disk(env.disk),
        *check_hygiene(
            env.hygiene_error,
            env.hygiene_uncovered,
            env.hygiene_shadowed,
            env.hygiene_root_owned or (),
        ),
        *_check_lane(env),
        *_check_resources(env),
        *_check_hub_auth(env.hub_url, env.hub_auth),
        *_check_hub(env.hub_url, env.hub_probe),
        *check_serve_snapshot(env.serve_snapshot_view),
        *check_dashboard_api(env.dashboard_api_view),
        *(
            check_profiles(env.profile_state, env.dep_results)
            if env.profile_state is not None
            else []
        ),
    ]


def exit_code(checks: Sequence[Check]) -> int:
    """0 ok or warn only, 1 at least one fail, 3 the manager bus is gone.

    Only an unreachable bus selects 3: a linger failure, or a
    user-manager or drive-timer failure with the bus fix. A bad
    `agents.unit_prefix` is an ordinary fail with exit 1.
    """
    for check in checks:
        if check.status != "fail":
            continue
        if check.name == "linger":
            return UNREACHABLE
        if check.name == "user-manager" and check.fix == _MANAGER_BUS_FIX:
            return UNREACHABLE
        if check.name == "drive-timer" and check.fix == _MANAGER_BUS_FIX:
            return UNREACHABLE
    if any(c.status == "fail" for c in checks):
        return 1
    return OK


_SYMBOLS = {"ok": "✓", "warn": "!", "fail": "✗"}


def render(checks: Sequence[Check], json_mode: bool = False) -> str:
    """The report: one line per check, or one JSON document."""
    if json_mode:
        document = {
            "schema_version": SCHEMA_VERSION,
            "checks": [
                {"name": c.name, "status": c.status, "detail": c.detail, "fix": c.fix}
                for c in checks
            ],
        }
        return json.dumps(document, indent=2) + "\n"
    lines = []
    for check in checks:
        lines.append(f"{_SYMBOLS[check.status]} {check.name}: {check.detail}")
        if check.status != "ok":
            lines.append(f"  fix: {check.fix}")
    return "\n".join(lines) + "\n"


#: The last-run record lives in `doctorrecord`, the light module
#: the snapshot layer reads through; this module only writes it (in
#: `cmd_doctor`, converting `Check` rows to plain dicts once there).


# ------------------------------------------------------------ production


def check_state_dirs(env: Mapping[str, str] | None = None) -> str | None:
    """None when the state and config dirs exist, take a probe write,
    and are owner-only.

    New dirs are created owner-only through `paths.ensure_dir`; an
    existing group- or world-writable dir fails instead of being
    tightened, so the operator fixes it by hand. The `gh` shim and
    every resolving eligibility policy file must be free of group
    and world write bits too: either runs with the operator's uid on
    the next pass. The probe goes through the one atomic-write helper
    and is removed after, so a passing check leaves nothing behind.
    The probe name carries the pid so two concurrent doctors do not
    share it.
    """
    try:
        state_dir = paths.state_dir(env)
        config_dir = paths.config_dir(env)
    except paths.PathError as err:
        return str(err)
    for target in (state_dir, config_dir):
        try:
            paths.ensure_dir(target)
            probe = os.path.join(target, f".doctor-probe-{os.getpid()}")
            paths.atomic_write_text(probe, "ok")
            try:
                os.unlink(probe)
            except FileNotFoundError:
                pass
        except OSError as err:
            return f"{target} is not writable: {err}"
        if paths.is_group_or_world_writable(target):
            return (
                f"{target} is group- or world-writable: "
                "run `chmod 700` on the state and config dirs"
            )
    try:
        from korapy.github import ghshim
    except ImportError:
        ghshim = None  # type: ignore[assignment]
    if ghshim is not None:
        shim = os.path.join(ghshim.shim_dir(state_dir), ghshim.SHIM_NAME)
        if os.path.exists(shim) and paths.is_group_or_world_writable(shim):
            return (
                f"{shim} is group- or world-writable: "
                "reinstall the shim so only the owner can write it"
            )
    try:
        policy_files = [source for _, _, source in projects.policy_sources(config_dir) if source]
    except Exception as err:  # noqa: BLE001 - the drive-projects row owns the registry detail
        return f"cannot list eligibility policy files: {err}"
    for source in policy_files:
        if os.path.isfile(source) and paths.is_group_or_world_writable(source):
            return (
                f"{source} is group- or world-writable: "
                "only the owner may write an eligibility policy file"
            )
    return None


def _resolved_settings(
    start: str, env: Mapping[str, str] | None = None
) -> tuple[settings.Resolved | None, str | None]:
    """(resolved, error): the settings and their failure, resolved once."""
    try:
        return settings.load(root=settings.find_root(start), env=env), None
    except (settings.SettingsError, paths.PathError) as err:
        return None, str(err)


def _production_settings(
    env: Mapping[str, str] | None = None,
) -> tuple[settings.Resolved | None, str | None]:
    """The live settings without ever raising on a deleted working directory."""
    try:
        start = os.getcwd()
    except OSError as err:
        return None, f"cannot determine the working directory: {err}"
    return _resolved_settings(start, env)


def check_settings(start: str, env: Mapping[str, str] | None = None) -> str | None:
    """None when the host config and the ops root's file resolve."""
    return _resolved_settings(start, env)[1]


def load_freeze_view(resolved: settings.Resolved | None):
    """The freeze reading, or the exception reading it raised.

    Only production builds it; tests inject the view into `Env`
    directly. A missing freeze file is None (no row); an unreadable
    one is the exception the `drive-freeze` row fails on. Reading
    never lists units or reaches the tracker.
    """
    if resolved is None:
        max_age_s = freeze.DEFAULT_MAX_AGE_S
    else:
        try:
            max_age_s = resolved["freeze.max_age_s"]
        except KeyError:
            max_age_s = freeze.DEFAULT_MAX_AGE_S
    try:
        path = freeze.freeze_path()
    except paths.PathError as err:
        return err
    try:
        return freeze.freeze_view(path, now=time.time(), max_age_s=max_age_s)
    except freeze.FreezeError as err:
        return err
    except OSError as err:
        return err


def load_pause_view(resolved: settings.Resolved | None):
    """The pause reading, or the exception reading it raised.

    Only production builds it; tests inject the view into `Env`
    directly. No pause file and no freeze is None (no row); a corrupt
    freeze or an unreadable state dir is the exception the
    `drive-pause` row fails on. Reading never lists units or reaches
    the tracker.
    """
    try:
        pause_file = drivestate.pause_path()
        hard_pause_file = drivestate.hard_pause_path()
        freeze_file = freeze.freeze_path()
    except paths.PathError as err:
        return err
    try:
        return pause.pause_view(pause_file, hard_pause_file, freeze_file, now=time.time())
    except freeze.FreezeError as err:
        return err
    except OSError as err:
        return err


def load_dep_results() -> tuple[list[deps.Result], str | None]:
    """(results, error): the dep probes and their load failure, gathered once."""
    try:
        return deps.check_all(deps.load()), None
    except (
        tomllib.TOMLDecodeError,
        UnicodeDecodeError,
        OSError,
        TypeError,
        KeyError,
        re.error,
    ) as err:
        return [], str(err)


def load_quota_view(resolved: settings.Resolved | None):
    """The quota freshness view, or the exception reading it raised.

    Only production builds it; tests inject the view into `Env`
    directly. A missing accounts file is an empty pool, never an
    error; an unreadable pool or ledger is the exception the one
    `quota` row warns about. Reading never runs a reader.
    """
    if resolved is None:
        low_pct = quota.DEFAULT_LOW_PCT
    else:
        try:
            low_pct = resolved["quota.low_pct"]
        except KeyError:
            low_pct = quota.DEFAULT_LOW_PCT
    try:
        pool = accounts.providers()
    except (paths.PathError, accounts.AccountsError) as err:
        return err
    try:
        ledger = quota_ledger.load()
    except (paths.PathError, quota_ledger.LedgerError) as err:
        return err
    try:
        return quotacli.snapshot(pool, ledger, time.time(), low_pct=low_pct)
    except Exception as err:  # noqa: BLE001 - a broken view is report data, never a traceback
        return err


def load_readers(config_dir: str | None = None) -> list[tuple[str, str, str]]:
    """(provider, entry, error) for every reader that does not load."""
    try:
        found, dirs = accounts.pool(config_dir)
    except (accounts.AccountsError, paths.PathError) as err:
        return [("", "", str(err))]
    errors = []
    for provider in found:
        try:
            accounts.load_reader(provider.reader, reader_dirs=dirs)
        except accounts.AccountsError as err:
            errors.append((provider.name, provider.reader, str(err)))
    return errors


def production_run(argv: Sequence[str]) -> object:
    """The real loginctl seam. Only the CLI builds it; tests never call this."""
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=10)


def production_list_fn(prefix: str) -> list:
    """The real unit listing. Only the CLI builds it; tests never call this."""
    return units.list_units(prefix)


def production_git(args: Sequence[str], cwd: str):
    """The git seam for the origin and default-branch lookups. Only the CLI builds it.

    `remote get-url` stays local; `ls-remote --symref` reaches the
    remote the same way the labels read does. Anything git cannot run
    reads as None so the caller degrades to a warn row, never a
    traceback. Tests inject a fake. Kept separate from `syncli.git`
    on purpose: this one runner feeds every git read in the report
    (board sites, repo sites, default-branch lookups), while
    `syncli.git` feeds sync, mirror and launch; sharing one would
    couple the report seam to the sync seam.
    """
    from korapy.gitenv import clean_env

    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=clean_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def production_tracker_factory(tracker_repo: str):
    """One labels tracker per tracker repo, through the one factory.

    Labels live on the repository whatever the tracker variant, so
    every repo reads through the labels construction; the runners stay
    the factory's production ones. Only the CLI calls this; tests pass
    a fake. `max_pages` is unused by the labels construction.
    """
    from korapy import trackers

    return trackers.build_tracker(variant="labels", board=None, max_pages=1)


def production_board_fetch(board_config: settings.BoardConfig) -> object:
    """The live board snapshot fetch. Only the CLI builds it; tests never call this.

    Routed through the one tracker factory, so the doctor reads the
    board through the same construction as sync, mirror and drive.
    """
    from korapy import trackers
    from korapy.github import gh

    return trackers.board_snapshot_for(board_config, run=gh.run)


def production_board_issue_refs(board_config: settings.BoardConfig) -> object:
    """The live board membership fetch. Only the CLI builds it; tests never call this.

    Membership only, through the same construction: no field values
    and no REST reads. The doctor diffs it against the store's open
    rows for the missing-from-board row.
    """
    from korapy import trackers
    from korapy.github import gh

    return trackers.board_issue_refs_for(board_config, run=gh.run)


def load_repo_maps(*, git) -> dict | None:
    """Per-project short-to-tracker maps for the live report, or None.

    Resolves every registered project through the shared short-map
    resolver, so the `worker-stalled` row joins registry tickets to
    store rows exactly like the pass. A registry that does not load,
    or a project whose repos do not resolve, is None (the check falls
    back to the raw spelling join), never a guess and never a
    traceback. `git` is the required origin seam (tests pass a fake).
    Only the CLI calls this; tests inject `repo_maps` directly.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    try:
        return dict(repomaps.production_repo_maps(registered, git=git))
    except (settings.SettingsError, OSError):
        return None


def load_board_sites(settings_error: str | None, *, git) -> tuple[tuple, str | None]:
    """Board-mode sites for the live report, or ((), error) that names it.

    Read-only: plain file reads plus the resolved per-repo tables and
    one local origin read per entry without an explicit
    `tracker.repo`. When the settings themselves failed, there is
    nothing to assemble, and the settings row already carries the
    failure. `git` is the required origin seam (tests pass a fake);
    the one runner reaches the helper, not two.
    """
    if settings_error is not None:
        return (), None
    try:
        root = settings.find_root(os.getcwd())
    except OSError:
        return (), None
    if root is None:
        return (), None
    sites, error = boarddoctor.sites_from_settings(root, git=git)
    return tuple(sites), error


def _default_branch(origin: str, path: str, git) -> tuple[str, str | None]:
    """The remote's advertised default branch state through the git seam.

    One `git ls-remote --symref` against the remote: a `ref:` line for
    `HEAD` names the default branch ("ok"); a clean read that
    advertises none means the remote has no default branch ("missing",
    so the row fails instead of reading as an ok note). A failed or
    unrunnable read maps to a cause, so the row warns naming it, never
    a traceback. The labels read already reaches the network, so this
    read adds no new kind of access; it asks the remote itself rather
    than trusting the clone's cached `origin/HEAD`.
    """
    try:
        proc = git(["ls-remote", "--symref", origin, "HEAD"], path)
    except Exception as err:  # noqa: BLE001 - a failed git read is report data
        return "unknown", f"cannot read the default branch on {origin}: {err}"
    if proc is None:
        return "unknown", f"cannot read the default branch on {origin}: cannot run git in {path}"
    if getattr(proc, "returncode", 1) != 0:
        detail = (getattr(proc, "stderr", "") or "").strip() or (
            f"git exited {getattr(proc, 'returncode', 1)}"
        )
        return "unknown", f"cannot read the default branch on {origin}: {detail}"
    for line in (getattr(proc, "stdout", "") or "").splitlines():
        head, _, target = line.partition("\t")
        if target == "HEAD" and head.startswith("ref: refs/heads/"):
            branch = head[len("ref: refs/heads/") :]
            if branch:
                return "ok", None
    return "missing", None


def _push_reading(origin: str, push_probe) -> str | None:
    """The site's push mode from the gathered probe readings, or None.

    `push_probe` is the `(ssh_ok, gh_ok)` pair gathered once per
    report, or None when the caller has no reading: then the report
    carries no push row. The one resolver (`pushenv.resolve`) maps the
    pair and the origin to the row's reading, so the report agrees with
    every path that pushes; the pair arrives as injected probes, so the
    seams never run twice.
    """
    if push_probe is None or not origin:
        return None
    ssh_ok, gh_ok = push_probe
    return pushenv.resolve(origin, ssh_probe=lambda: ssh_ok, gh_login=lambda: gh_ok).mode


def _repo_site(
    root: str, name: str, *, git, tracker_factory, push_probe=None
) -> repodoctor.RepoSite:
    """One repo's remote readings: the origin URL plus label presence.

    Read-only: one local `git remote get-url` per clone (no network),
    one label listing per tracker repo, and one `git ls-remote
    --symref` for the remote's default branch, all only when a remote
    is set. Every gather failure degrades to an "unknown" reading
    naming the repo and the cause, never a raise. `push_probe` is the
    `(ssh_ok, gh_ok)` pair gathered once per report (None for no push
    row); the same pair feeds every site, so the probe runs once, not
    per repo.
    """
    try:
        resolved = settings.load(root, repo=name)
    except (settings.SettingsError, paths.PathError, OSError) as err:
        return repodoctor.RepoSite(name, None, cause=str(err))
    clone = resolved["clone.path"]
    if not clone:
        repo, problem = syncli.tracker_repo(root, name, resolved, git)
        return repodoctor.RepoSite(name, None, cause=problem, tracker_repo=repo)
    path = settings.abs_clone(root, clone)
    try:
        proc = git(["remote", "get-url", "origin"], path)
    except Exception as err:  # noqa: BLE001 - a failed git read is report data
        return repodoctor.RepoSite(
            name, None, cause=f"cannot read the origin remote of {path}: {err}"
        )
    if proc is None:
        return repodoctor.RepoSite(name, None, cause=f"cannot run git in {path}")
    if getattr(proc, "returncode", 1) != 0:
        stderr = (getattr(proc, "stderr", "") or "").strip()
        if "No such remote" in stderr:
            repo, problem = syncli.tracker_repo(root, name, resolved, git, origin="")
            if problem is not None:
                return repodoctor.RepoSite(name, None, cause=problem)
            return repodoctor.RepoSite(name, None, tracker_repo=repo)
        cause = stderr or f"git exited {getattr(proc, 'returncode', 1)}"
        return repodoctor.RepoSite(
            name,
            None,
            cause=f"cannot read the origin remote of {path}: {cause}:"
            " the clone needs a re-init here, not a new remote on the forge",
        )
    origin = (getattr(proc, "stdout", "") or "").strip()
    if not origin:
        repo, problem = syncli.tracker_repo(root, name, resolved, git, origin="")
        if problem is not None:
            return repodoctor.RepoSite(name, None, cause=problem)
        return repodoctor.RepoSite(name, None, tracker_repo=repo)
    push = _push_reading(origin, push_probe)
    tracker_repo, problem = syncli.tracker_repo(root, name, resolved, git, origin=origin)
    if problem is not None:
        return repodoctor.RepoSite(name, origin, push=push, cause=problem)
    try:
        repo_tracker = tracker_factory(tracker_repo)
    except KeyError:
        return repodoctor.RepoSite(name, origin, push=push, cause=f"no tracker for {tracker_repo}")
    except Exception as err:  # noqa: BLE001 - a failed factory is report data
        return repodoctor.RepoSite(name, origin, push=push, cause=str(err))
    try:
        missing = repo_tracker.missing_labels(tracker_repo, hold_label=resolved["board.hold_label"])
    except Exception as err:  # noqa: BLE001 - a failed read is report data
        return repodoctor.RepoSite(name, origin, push=push, cause=str(err))
    try:
        canonical = repo_tracker.canonical_repo(tracker_repo)
    except Exception:  # noqa: BLE001 - an unreadable name is no row, never a traceback
        canonical = None
    branch, branch_cause = _default_branch(origin, path, git)
    if branch_cause is not None:
        return repodoctor.RepoSite(
            name,
            origin,
            push=push,
            labels="missing" if missing else "ok",
            cause=branch_cause,
            tracker_repo=tracker_repo,
            canonical=canonical,
        )
    return repodoctor.RepoSite(
        name,
        origin,
        push=push,
        branch=branch,
        labels="missing" if missing else "ok",
        tracker_repo=tracker_repo,
        canonical=canonical,
    )


def load_repo_sites(
    settings_error: str | None, *, git, tracker_factory, push_probe=None
) -> tuple[repodoctor.RepoSite, ...]:
    """Remote-dependent sites for the live report. Never raises.

    Read-only like `load_board_sites`: plain file reads, one local git
    read per clone, one remote default-branch read, one label listing
    per tracker repo. Without settings there are no sites (the settings
    row already carries the failure); a repo whose own gathering fails
    still gets warn rows naming it and the cause. `push_probe` is the
    `(ssh_ok, gh_ok)` pair gathered once per report (None for no push
    row); the same pair feeds every site.
    """
    if settings_error is not None:
        return ()
    try:
        root = settings.find_root(os.getcwd())
    except OSError:
        return ()
    if root is None:
        return ()
    try:
        names = settings.repo_names(root)
    except (settings.SettingsError, OSError):
        return ()
    return tuple(
        _repo_site(root, name, git=git, tracker_factory=tracker_factory, push_probe=push_probe)
        for name in names
    )


def load_prompts_state() -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
    """(invalid, stale, error) for the prompt overrides, gathered once.

    Every failure to look is data for a failing row, never a traceback:
    a broken settings file, a relative config path or an unreadable cwd.
    """
    try:
        found = prompts.check(settings.find_root(os.getcwd()))
    except (prompts.PromptsError, settings.SettingsError, paths.PathError, OSError) as err:
        return (), (), str(err)
    invalid = tuple(f"{role}: {found.invalid[role]}" for role in sorted(found.invalid))
    return invalid, tuple(found.stale), None


def load_disk_pressure(resolved) -> str:
    """The live disk pressure, best effort: `unknown` when unreadable."""
    from korapy import disk as _disk

    try:
        readings = _disk.read(
            [paths.state_dir(), paths.cache_dir(), paths.sessions_dir()],
            usage=_disk.production_usage,
        )
        if resolved is None:
            return _disk.pressure(
                readings,
                min_free_pct=settings.REGISTRY["disk.min_free_pct"].default,
                min_free_gb=settings.REGISTRY["disk.min_free_gb"].default,
            )
        return _disk.pressure(
            readings,
            min_free_pct=resolved["disk.min_free_pct"],
            min_free_gb=resolved["disk.min_free_gb"],
        )
    except Exception:  # noqa: BLE001 - a broken dir reads as unknown, never a traceback
        return _disk.UNKNOWN


def _read_text(path: str) -> str:
    """One file read for the resource sensors; tests inject a fake."""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _read_pressure(reader) -> tuple[float | None, float | None]:
    """The measured host pressure through the injected file reader.

    Unreadable or unparsable files read as unknown (None), never raising:
    a half-blind host still decides on the half it can see, and unknown
    never blocks admission. `reader` is the same seam the sensor check
    uses, so tests inject one fake for both.
    """
    try:
        loadavg = reader(pressure.LOADAVG_PATH)
    except OSError:
        loadavg = None
    try:
        meminfo = reader(pressure.MEMINFO_PATH)
    except OSError:
        meminfo = None
    try:
        ncpu = os.cpu_count()
    except Exception:  # noqa: BLE001 - any counter failure reads as unknown
        ncpu = None
    reading = pressure.read(loadavg, meminfo, ncpu)
    return (reading.load_per_cpu, reading.mem_available_pct)


def _token_hit(name, tokens):
    """Whether `name` carries a worktree token on a non-alphanumeric boundary.

    Substring matching alone fires on generic main-clone tokens (`main`
    matches `domain`); the boundary keeps those quiet while ticket
    tokens (`1102-slug` in `build-1102-slug`) still hit.
    """
    return any(
        re.search(r"(?<![A-Za-z0-9])" + re.escape(token) + r"(?![A-Za-z0-9])", name)
        for token in tokens
    )


def _uncovered_under(base, tokens, grounds, ticket_grounds, rules):
    """`(uncovered, shadowed)` token-carrying paths at the top two levels.

    Per-ticket artifacts nest one level down (`<base>/<project>/build-<ticket>`),
    so both the top entries and their immediate children are checked; anything
    deeper stays out (a full walk is too heavy for a health report). Symlinked
    dirs are not descended. `uncovered` holds paths outside every declared
    root that need a rule: entries with a ticket-template shape, or every
    token-carrier when no ticket-keyed rule exists yet. `shadowed` holds
    paths under a ticket-keyed root that match no rule's template: planning
    drops those with a note, so they are reported separately instead of
    reading as covered.
    """
    uncovered: list[str] = []
    shadowed: list[str] = []

    def consider(entry_name, full):
        if not _token_hit(entry_name, tokens):
            return
        real = os.path.realpath(full)
        if disk._inside(real, grounds):
            if disk._inside(real, ticket_grounds) and not hygiene.matches_ticket_template(
                rules, entry_name
            ):
                shadowed.append(full)
            return
        if ticket_grounds and not hygiene.matches_ticket_template(rules, entry_name):
            return
        uncovered.append(full)

    try:
        top = sorted(os.listdir(base))
    except OSError:
        return uncovered, shadowed
    for entry_name in top:
        full = os.path.join(base, entry_name)
        consider(entry_name, full)
        try:
            if os.path.islink(full) or not os.path.isdir(full):
                continue
            children = sorted(os.listdir(full))
        except OSError:
            continue
        for child in children:
            consider(child, os.path.join(full, child))
    return uncovered, shadowed


def load_hygiene_view(settings_error, *, root=None, env=None, run=None):
    """`(error, uncovered, shadowed)` for the hygiene row, `(None, None, None)` with no reading.

    `error` names rules that cannot run (a bad rule): the row fails
    loudly, never silently doing nothing. `uncovered` lists per-ticket artifact paths under the
    cache or state base that no declared rule root covers: the row
    warns naming them. `shadowed` lists token-carrying paths under a
    ticket-keyed root that match no rule's template (planning drops
    them with a note): the row names them separately instead of
    reading them as covered. Anything unreadable on the way there
    reads as no reading, never a failure here: the settings row
    already covers broken ground. Only production calls this; tests
    inject the triple into `Env` directly, or pass a temp root with
    fakes.
    """
    if settings_error is not None:
        return (None, None, None)
    if root is None:
        try:
            root = settings.find_root(os.getcwd())
        except (OSError, settings.SettingsError):
            return (None, None, None)
    if not root:
        return (None, None, None)
    try:
        hrules = hygiene.rules(root)
    except settings.SettingsError as err:
        return (str(err), None, None)
    try:
        resolved = settings.load(root=root, env=env)
        wt_setting = resolved["git.worktrees"]
    except (settings.SettingsError, KeyError):
        wt_setting = None
    try:
        hroots = hygiene.declared_roots(hrules, root=root, env=env, worktrees_setting=wt_setting)
    except settings.SettingsError as err:
        return (str(err), None, None)
    listing = diskcli.ticket_worktrees(root, wt_setting, run=run)
    if listing.failed:
        # A listing that cannot prove which worktrees are gone proves
        # nothing: no reading beats a half-blind warning.
        return (None, None, None)
    tokens = {hygiene.worktree_token(path) for path, _repo in listing.pairs}
    tokens.update(hygiene.worktree_token(main) for main in listing.mains)
    if not tokens:
        return (None, [], [])
    grounds = [os.path.realpath(value) for value in hroots.values()]
    ticket_grounds = [
        os.path.realpath(hroots[name])
        for name, rule in hrules.items()
        if rule.kind == "dir" and rule.selector == "worktree" and name in hroots
    ]
    uncovered: list[str] = []
    shadowed: list[str] = []
    for base in (paths.cache_dir(env), paths.state_dir(env)):
        found, hid = _uncovered_under(base, tokens, grounds, ticket_grounds, hrules)
        uncovered.extend(found)
        shadowed.extend(hid)
    return (None, sorted(set(uncovered)), sorted(set(shadowed)))


def load_root_owned_view(settings_error, *, root=None, env=None):
    """`["rule <name> (project <repo>): <path>", ...]`, `[]` or None.

    The declared-root entries the sweep cannot delete, each naming its
    rule and project. None when there is no reading (a settings error,
    no root, bad rules or unreadable roots): the hygiene row already
    covers broken ground. Only production calls this; tests inject the
    list into `Env` directly.
    """
    if settings_error is not None:
        return None
    if root is None:
        try:
            root = settings.find_root(os.getcwd())
        except (OSError, settings.SettingsError):
            return None
    if not root:
        return None
    try:
        hrules = hygiene.rules(root)
    except settings.SettingsError:
        return None
    if not hrules:
        return []
    try:
        resolved = settings.load(root=root, env=env)
        wt_setting = resolved["git.worktrees"]
    except (settings.SettingsError, KeyError):
        wt_setting = None
    try:
        hroots = hygiene.declared_roots(hrules, root=root, env=env, worktrees_setting=wt_setting)
    except settings.SettingsError:
        return None
    return sorted(hygiene.find_root_owned(hrules, hroots))


def _load_heavy_lane():
    """(lane, error, path, size, mtime) for the heavy rows, never raising.

    Best effort per aspect like every other reading here: a missing
    file reads as no lane (the row renders an empty queue), a busy lock
    reads as no lane (transient, gone by the next run), and only a
    present-but-corrupt file lands in error with the documented
    move-aside repair.
    """
    try:
        path = heavy.lane_path()
    except (paths.PathError, OSError):
        return None, None, "", None, None
    size = mtime = None
    try:
        probe = os.stat(path)
        size, mtime = probe.st_size, probe.st_mtime
    except OSError:
        pass
    try:
        return heavy.read_lane(), None, path, size, mtime
    except heavy.LaneLocked:
        return None, None, path, size, mtime
    except heavy.HeavyError as err:
        return None, str(err), path, size, mtime
    except (OSError, paths.PathError, ValueError) as err:
        return None, f"cannot read the lane file at {path}: {err}", path, size, mtime


def _load_heavy_estimates():
    """The per-key ledger estimates for the stuck-holder row, never raising."""
    try:
        rows, _sources, _skipped = heavy.collect_ledger_rows()
    except (heavy.HeavyError, OSError, paths.PathError):
        return {}
    try:
        return heavy.estimates_for(rows)
    except heavy.HeavyError:
        return {}


def _load_heavy_wait_factor(resolved):
    """The configured wait multiplier for the stuck-holder row, never raising."""
    try:
        raw = resolved.heavy if resolved is not None else None
    except AttributeError:
        return heavy.DEFAULT_WAIT_FACTOR
    try:
        cfg = heavy.check_table(raw, "<settings>")
    except (settings.SettingsError, heavy.HeavyError):
        return heavy.DEFAULT_WAIT_FACTOR
    if cfg is None:
        return heavy.DEFAULT_WAIT_FACTOR
    return cfg.wait_factor


def load_resource_readings(
    resolved: settings.Resolved | None,
    *,
    list_fn: Callable[[str], list],
    run: Callable[[Sequence[str]], object],
    read=None,
    now=None,
) -> resourcedoctor.ResourceReadings | None:
    """The host-budget readings for the `resources*` rows, or None without settings.

    Best effort per aspect: an unreadable ledger, marker, delegation file,
    sensor or slice listing is report data, never a traceback. Only the CLI
    calls this; tests inject `ResourceReadings` data instead.
    """
    if resolved is None:
        return None
    reader = read or _read_text
    moment = now if now is not None else time.time()
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        registered = []
    ledger_path = host_ledger.ledger_path()
    try:
        ledger = host_ledger.load(ledger_path)
    except host_ledger.LedgerError as err:
        ledger, ledger_error = None, str(err)
    else:
        ledger_error = None
    try:
        foreign_ignored = tuple(host_ledger.ignored_drop_ins(host_ledger.claims_dir(ledger_path)))
    except (host_ledger.LedgerError, OSError):
        foreign_ignored = ()
    try:
        state = paths.state_dir()
    except paths.PathError as err:
        state, marker, marker_error = "", None, str(err)
    else:
        marker_path = host_ledger.marker_path(ledger_path)
        try:
            marker, marker_error = reader(marker_path).strip(), None
        except FileNotFoundError:
            marker, marker_error = None, None
        except (OSError, ValueError) as err:
            marker, marker_error = None, f"cannot read the ledger marker at {marker_path}: {err}"
    try:
        available = units.read_controllers(read=reader)
    except units.UnitsError as err:
        available, controllers_error = None, str(err)
    else:
        controllers_error = None
    sensor_errors = resourcedoctor.load_sensor_errors(read=reader)
    pressure_values = _read_pressure(reader)
    names = [units.HOST_SLICE]
    for entry in registered:
        try:
            names.append(units.project_slice(entry.name))
        except units.UnitsError:
            continue
    slices = resourcedoctor.load_slice_actual(names, run=run)
    prefixes = {entry.unit_prefix for entry in registered}
    try:
        own_prefix = str(resolved["agents.unit_prefix"])
    except KeyError:
        own_prefix = ""
    if own_prefix:
        prefixes.add(own_prefix)
    try:
        registry_cfg = registry.config(resolved)
    except (settings.SettingsError, paths.PathError):
        registry_cfg = None
    entries: dict = {}
    listed: list = []
    if registry_cfg is not None:
        try:
            listed = registry.visible(moment, registry_cfg)
        except (paths.PathError, settings.SettingsError, registry.RegistryError):
            listed = []
        for entry, _row_state in listed:
            entries.setdefault(entry.get("id"), entry)
    live_roles = resourcedoctor.load_live_roles(prefixes, list_fn=list_fn, entries=entries)
    tables = resolved.resources
    priced = frozenset(tables.roles) if tables is not None else frozenset()
    try:
        where = settings.host_config_path()
    except paths.PathError:
        where = "the host config"
    try:
        base = resources.config(resolved)
        try:
            total_cap = resolved["admission.total_cap"]
        except KeyError:
            total_cap = admission.DEFAULT_TOTAL_CAP
        shares = projects.budget_shares(registered, total_cap=total_cap)
        foreign = (ledger or {}).get("foreign", [])
        if not isinstance(foreign, list):
            foreign = []
        limits = resources.join(base, shares, foreign, where=where)
    except (settings.SettingsError, resources.LimitsError) as err:
        limits, limits_error = None, str(err)
    else:
        limits_error = None
    if limits is not None and limits.pressure is not None:
        pressure_caps = (
            limits.pressure.max_load_per_cpu,
            limits.pressure.min_mem_available_pct,
        )
    else:
        pressure_caps = (
            pressure.DEFAULT_MAX_LOAD_PER_CPU,
            pressure.DEFAULT_MIN_MEM_AVAILABLE_PCT,
        )
    heavy_lane, heavy_error, heavy_path, heavy_bytes, heavy_mtime = _load_heavy_lane()
    charged = resourcedoctor.charged_by_project(
        registered,
        listed,
        list_fn,
        limits.roles if limits is not None else {},
        own_prefix,
    )
    loaded = resourcedoctor.load_unit_samples(
        prefixes, entries, list_fn=list_fn, run=run, now=moment
    )
    if loaded is None:
        unit_samples, units_excluded = None, 0
    else:
        unit_samples, units_excluded = loaded.samples, loaded.excluded
    return resourcedoctor.ResourceReadings(
        host=limits.host if limits is not None else None,
        shares=dict(limits.projects) if limits is not None else {},
        foreign=list(limits.foreign) if limits is not None else [],
        gone_s=limits.gone_s if limits is not None else resources.DEFAULT_GONE_S,
        now=moment,
        limits_error=limits_error,
        priced_roles=priced,
        live_roles=live_roles,
        controllers=available,
        controllers_error=controllers_error,
        ledger=ledger,
        ledger_error=ledger_error,
        ledger_path=ledger_path,
        marker=marker,
        marker_error=marker_error,
        state_dir=state,
        marker_path=host_ledger.marker_path(ledger_path),
        sensor_errors=sensor_errors,
        slices=slices,
        config_path=where,
        pressure=pressure_values,
        pressure_caps=pressure_caps,
        foreign_ignored=foreign_ignored,
        heavy_lane=heavy_lane,
        heavy_error=heavy_error,
        heavy_path=heavy_path,
        heavy_bytes=heavy_bytes,
        heavy_mtime=heavy_mtime,
        heavy_now=moment,
        heavy_estimates=_load_heavy_estimates(),
        heavy_wait_factor=_load_heavy_wait_factor(resolved),
        role_charges=dict(tables.roles) if tables is not None else {},
        unit_samples=unit_samples,
        units_excluded=units_excluded,
        charged_by_project=charged,
    )


def load_project_report() -> tuple[list[str], list[tuple[str, str, str | None]] | None]:
    """Registry problems plus every resolving policy entry, in one pass.

    Returns (problems, sources): `sources` holds one (project, entry,
    source file) per resolving entry, or None when the registry cannot
    even be listed. Each policy module imports once here, so a policy's
    top-level code runs once per report, not once per answer. A
    gathering failure is one problem and no sources, never a
    traceback. The one loader for the live report; the two readers
    below are thin views over it.
    """
    try:
        problems, sources = projects.check_and_sources()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError) as err:
        return [str(err)], None
    return problems, list(sources)


def unreadable_area_counts(entries) -> dict:
    """Per-project `(pulls unreadable)` area skip counts. Pure.

    Reads parsed journal entries, so the caller owns the file read:
    only `skip` events with code `area` naming the outage count.
    """
    counts: dict = {}
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        if entry.get("event") != "skip" or entry.get("code") != "area":
            continue
        if "(pulls unreadable)" not in str(entry.get("reason", "")):
            continue
        project = entry.get("project") or ""
        counts[project] = counts.get(project, 0) + 1
    return counts


def load_area_report() -> list[AreaSite] | None:
    """Per-project area-lock readings for the live report, or None.

    A project opted in (non-empty `drive.area_prefix`) reports whether
    any of its repos maps the board `area` column, plus its
    `(pulls unreadable)` area skip count from the live journal (0 when
    the journal is missing or unreadable). A project whose area
    configuration fails to resolve reports with the message, so the
    check names it instead of reading it as opted out. Every fallible
    gathering degrades to report data, never a traceback. Only the
    CLI calls this; tests inject AreaSite data instead.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    try:
        with open(drivestate.journal_path(), encoding="utf-8") as handle:
            raw = handle.read().splitlines()
    except OSError:
        raw = []
    entries = []
    for line in raw:
        if not line.strip():
            continue
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    counts = unreadable_area_counts(entries)
    try:
        from korapy import repomaps

        area_configs, area_errors = repomaps.area_configs_for(registered)
    except Exception:  # noqa: BLE001 - without prefixes no row holds an area
        area_configs = {}
        area_errors = {}
    sites = []
    for project in registered:
        if project.name not in area_configs and project.name not in area_errors:
            continue
        message = area_errors.get(project.name, "")
        if message:
            sites.append(AreaSite(project.name, "", False, counts.get(project.name, 0), message))
            continue
        prefix = area_configs[project.name][0]
        column = False
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError:
            names = []
        for name in names:
            try:
                entry = settings.load(root=project.root, repo=name)
            except settings.SettingsError:
                continue
            if entry.board is not None and entry.board.area_column:
                column = True
                break
        sites.append(AreaSite(project.name, prefix, column, counts.get(project.name, 0)))
    return sites


def load_merge_auto_report() -> list[MergeAutoSite] | None:
    """Per-project auto-merge readings for the live report, or None.

    A project whose resolved `merge.auto` is on reports it, so the
    opt-in stays visible; the off default reports nothing. Every
    fallible gathering degrades to report data, never a traceback:
    an unreadable registry reads as no reading (the projects row
    already fails), and a project whose config does not resolve is
    skipped (its settings error already reads through that row).
    Only the CLI calls this; tests inject MergeAutoSite data
    instead.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    sites = []
    for project in registered:
        try:
            auto = settings.load(root=project.root)[merge.AUTO_SETTING]
        except settings.SettingsError:
            continue
        sites.append(MergeAutoSite(project.name, bool(auto)))
    return sites


def load_pass_view() -> dict | None:
    """The drive pass reading for the live report, or None.

    `{"pending_since": at, "unknown_branches": [...],
    "running_branches": [...]}` names the last `pass_start` with no
    `pass_end` after it (`{"pending_since": None}` when every pass
    finished) plus the repositories the last pass found with no
    default-branch signal at all (the last `branch_unknown` event's
    repo list) and the repositories found still running (the last
    `branch_running` event's repo list). A missing or unreadable
    journal is None (no row: with no reading the row cannot judge).
    Blank and corrupt lines are skipped, the way the area report
    reads the same journal. Only the live journal is read: a
    `pass_start` rotated into an archive with no later `pass_end` in
    range goes quiet, so the row judges the recent window, not the
    whole history. Only the CLI calls this; tests inject the view
    directly.
    """
    try:
        with open(drivestate.journal_path(), encoding="utf-8") as handle:
            raw = handle.read().splitlines()
    except OSError:
        return None
    pending: float | None = None
    unknown: list = []
    running: list = []
    for line in raw:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        event = entry.get("event")
        at = entry.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            continue
        if event == "pass_start":
            pending = float(at)
        elif event == "pass_end":
            pending = None
        elif event == "branch_unknown":
            repos = entry.get("repos")
            if isinstance(repos, list) and all(isinstance(repo, str) and repo for repo in repos):
                unknown = list(repos)
        elif event == "branch_running":
            repos = entry.get("repos")
            if isinstance(repos, list) and all(isinstance(repo, str) and repo for repo in repos):
                running = list(repos)
    return {"pending_since": pending, "unknown_branches": unknown, "running_branches": running}


#: How many live journal lines the `held-transient` row reads: the
#: recent window its stranded verdict judges, like the pass view.
JOURNAL_TAIL_LINES = 500


def load_journal_tail(limit=JOURNAL_TAIL_LINES) -> list | None:
    """The recent drive journal tail as parsed dict rows, or None.

    Oldest first, at most `limit` rows. A missing journal reads None
    (no row: with no reading the row cannot judge). Blank and corrupt
    lines are skipped, the way the pass view reads the same journal.
    Only the live journal is read, so the row judges the recent
    window, not the whole history. Only the CLI calls this; tests
    inject the tail directly.
    """
    try:
        with open(drivestate.journal_path(), encoding="utf-8") as handle:
            raw = handle.read().splitlines()
    except OSError:
        return None
    found = []
    for line in raw:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            found.append(entry)
    return found[-limit:] if limit else []


def load_day_cap_view(resolved=None) -> dict | None:
    """The daily start cap reading for the live report, or None.

    `{"used", "cap", "held"}` from the raw
    `drive.max_starts_per_day` setting, the day counter and the last
    pass's cap skips; None with no reading, no journal yet, or the
    cap off (0). A bad setting reads as `{"error": ...}` so the row
    fails naming it. Only the CLI calls this; tests inject the view
    directly.
    """
    try:
        cfg = resolved if resolved is not None else settings.load(root=None)
    except settings.SettingsError:
        return None
    try:
        raw = cfg["drive.max_starts_per_day"]
    except KeyError:
        return None
    try:
        cap = drivestate.resolve_max_starts(raw)
    except ValueError:
        return {"error": "must not be negative"}
    if cap is None:
        return None
    moment = time.time()
    try:
        used = drivestate.read_day_count(drivestate.day_path(), drivestate._day_string(moment))
    except (OSError, drivestate.JournalError):
        return None
    held = 0
    try:
        status = drivestate.drive_status(
            now=moment,
            max_starts=raw,
            journal_path=drivestate.journal_path(),
            pause_path=drivestate.pause_path(),
            hard_pause_path=drivestate.hard_pause_path(),
            freeze_path=freeze.freeze_path(),
            day_path=drivestate.day_path(),
            lock_path=drivestate.lock_path(),
        )
    except (OSError, ValueError, drivestate.JournalError):
        status = None
    if isinstance(status, dict):
        skipped = status.get("skipped_by_reason")
        if isinstance(skipped, dict):
            count = skipped.get(drivestate.DAY_CAP_CODE, 0)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                held = count
    return {"used": used, "cap": cap, "held": held}


def load_starvation_view(log_path=None, state_path=None) -> dict | None:
    """The starvation reading for the live report, or None.

    `{"episode": ...}` carries the recorded episode (None when the
    fleet is quiet); `{"error": ...}` carries the exact message when
    the pass log or the notify state is unreadable or corrupt, so the
    row fails closed. Missing files read as no reading (a fleet with
    no passes yet), and an empty state file reads as a cleared
    episode. Only the CLI calls this with the defaults; tests inject
    the view directly or pass temporary paths.
    """
    log = log_path if log_path is not None else drivestate.starve_path()
    state_file = state_path if state_path is not None else drivestate.starve_state_path()
    log_missing = not os.path.exists(log)
    try:
        starve.read_pass_lines(log)
    except OSError:
        return {"error": f"starvation pass log {log} is unreadable"}
    except starve.StarveError as problem:
        return {"error": str(problem)}
    try:
        episode = starve.load_state(state_file)
    except starve.StarveError as problem:
        return {"error": str(problem)}
    if log_missing and episode is None:
        return None
    return {"episode": episode}


def load_read_starvation_view(path=None) -> dict | None:
    """The per-project read-starvation reading for the live report, or None.

    `{"passes": ..., "starved": ...}` carries the consecutive counts
    the pass recorded ({} when every project syncs within its share);
    `{"error": ...}` carries the exact message when the record is
    unreadable or corrupt, so the row fails closed. A missing file
    reads as no reading (no pass has recorded any starvation yet).
    Only the CLI calls this with the default; tests inject the view
    directly or pass temporary paths.
    """
    target = path if path is not None else drivestate.read_starvation_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return None
    except OSError:
        return {"error": f"read-starvation record {target} is unreadable"}
    except ValueError:
        return {"error": f"read-starvation record {target} is corrupt"}
    if not isinstance(raw, dict):
        return {"error": f"read-starvation record {target} is corrupt"}
    passes = raw.get("passes")
    if isinstance(passes, bool) or not isinstance(passes, int) or passes < 1:
        return {"error": f"read-starvation record {target} is corrupt"}
    starved = raw.get("starved")
    if not isinstance(starved, dict):
        return {"error": f"read-starvation record {target} is corrupt"}
    for entry in starved.values():
        if not isinstance(entry, dict):
            return {"error": f"read-starvation record {target} is corrupt"}
        consecutive = entry.get("consecutive")
        if isinstance(consecutive, bool) or not isinstance(consecutive, int) or consecutive < 1:
            return {"error": f"read-starvation record {target} is corrupt"}
        repos = entry.get("repos")
        if isinstance(repos, bool) or not isinstance(repos, int) or repos < 0:
            return {"error": f"read-starvation record {target} is corrupt"}
    return {"passes": passes, "starved": dict(starved)}


def load_pacer_starvation_view(path=None) -> dict | None:
    """The machine-wide pacer-starvation reading for the live report, or None.

    `{"passes": ..., "starved": {"pacer": ...}}` carries the
    consecutive stalled-pass count the pass recorded ({} when every
    pass syncs within the bucket); `{"error": ...}` carries the
    exact message when the record is unreadable or corrupt, so the
    row fails closed. A missing file reads as no reading (no pass
    has stalled at the bucket yet). Only the CLI calls this with the
    default; tests inject the view directly or pass temporary paths.
    """
    target = path if path is not None else drivestate.pacer_starvation_path()
    try:
        with open(target, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return None
    except OSError:
        return {"error": f"pacer-starvation record {target} is unreadable"}
    except ValueError:
        return {"error": f"pacer-starvation record {target} is corrupt"}
    if not isinstance(raw, dict):
        return {"error": f"pacer-starvation record {target} is corrupt"}
    passes = raw.get("passes")
    if isinstance(passes, bool) or not isinstance(passes, int) or passes < 1:
        return {"error": f"pacer-starvation record {target} is corrupt"}
    starved = raw.get("starved")
    if not isinstance(starved, dict):
        return {"error": f"pacer-starvation record {target} is corrupt"}
    entry = starved.get("pacer")
    if entry is not None:
        if not isinstance(entry, dict):
            return {"error": f"pacer-starvation record {target} is corrupt"}
        consecutive = entry.get("consecutive")
        if isinstance(consecutive, bool) or not isinstance(consecutive, int) or consecutive < 1:
            return {"error": f"pacer-starvation record {target} is corrupt"}
    return {"passes": passes, "starved": dict(starved)}


def load_project_problems() -> list[str]:
    """The registry problems for the live report: bad files and policy
    entries that do not resolve. A gathering failure is one problem
    naming it, never a traceback. One view over `load_project_report`,
    so reading problems never re-imports a policy module."""
    problems, _ = load_project_report()
    return problems


def load_project_policies() -> list[tuple[str, str, str | None]] | None:
    """Every resolving eligibility entry for the live report, as
    (project, entry, source file). Empty when nothing resolves: then
    the ok row stays generic and any failure already reads through
    `load_project_problems`. Entries that do not resolve are skipped
    here and reported there. One view over `load_project_report`, so
    reading sources never re-imports a policy module."""
    _, sources = load_project_report()
    return sources


def load_operator_problems(*, git) -> list[str] | None:
    """Operator disagreements on shared tracker repos, or None without a reading.

    Resolves every registered project's operators through the shared
    helper and judges the claims through `syncli.operator_disagreement`,
    the same judge the dispatch pass reads, so the report and the pass
    never disagree. A registry that does not load, or a project whose
    repos do not resolve, is None (no row: the projects row or the repo
    rows already carry the failure), never a guess and never a
    traceback. `git` is the required origin seam (tests pass a fake);
    the one runner reaches the helper, not two. Only the CLI calls
    this; tests inject `operator_problems` directly or call this with
    a fake git.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    claims = []
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError:
            return None
        entries, problem = syncli.repo_operators(project.root, names, git)
        if problem is not None or entries is None:
            return None
        for entry_name, (tracker_repo, ops) in entries.items():
            claims.append((project.name, entry_name, tracker_repo, ops))
    problem = syncli.operator_disagreement(claims)
    return [problem] if problem is not None else []


def load_hold_label_problems(*, git) -> list[str] | None:
    """Hold-label disagreements on shared tracker repos, or None without a reading.

    Resolves every registered project's hold label per `[[repo]]`
    entry through the REPO layer (the same layer `hold_labels_for`,
    setup and `new` read) and judges the claims through
    `syncli.hold_label_disagreement`, the same judge the dispatch
    pass reads, so the report and the pass never disagree. A registry
    that does not load, entries that do not resolve, or a label that
    does not load is None (no row: the projects, repo, quota or held
    rows already carry the failure), never a guess and never a
    traceback. `git` is the required origin seam (tests pass a fake);
    an entry that needs the origin spawns through it, but an explicit
    `tracker.repo` never does. Only the CLI calls this; tests inject
    `hold_label_problems` directly or call this with a fake git.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    claims = []
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError:
            return None
        entries, problem = syncli.repo_operators(project.root, names, git)
        if problem is not None or entries is None:
            return None
        for name, (tracker_repo, _ops) in entries.items():
            try:
                label = settings.load(root=project.root, repo=name)["board.hold_label"]
            except settings.SettingsError:
                continue
            claims.append((project.name, tracker_repo, label))
    problem = syncli.hold_label_disagreement(claims)
    return [problem] if problem is not None else []


def load_worker_stalled_hold_labels(*, git) -> dict | None:
    """{tracker repo: its ``board.hold_label``} for the stalled row, or None.

    Resolves every registered project's label per ``[[repo]]`` entry
    through the REPO layer (the same layer `load_hold_label_problems`
    and the loop's `hold_labels_for` read), so a card held under a
    custom label never warns as stalled. A repo whose entries
    disagree maps to None: its cards never warn, like the loop
    keeping such claims instead of judging them. None (no reading)
    means the registrations do not resolve, and then the row falls
    back to the host label, as today. `git` is the required origin
    seam (tests pass a fake). Only the CLI calls this; tests inject
    `Env.worker_stalled_hold_labels` directly.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    labels: dict = {}
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError:
            return None
        entries, problem = syncli.repo_operators(project.root, names, git)
        if problem is not None or entries is None:
            return None
        for name, (tracker_repo, _ops) in entries.items():
            try:
                label = settings.load(root=project.root, repo=name)["board.hold_label"]
            except settings.SettingsError:
                continue
            if tracker_repo in labels and labels[tracker_repo] != label:
                labels[tracker_repo] = None
            else:
                labels[tracker_repo] = label
    return labels


def load_profile_state(resolved, settings_error: str | None) -> ProfileState:
    """The profile readings for the live report, gathered once.

    Validates the declared profiles against the account pool and reads
    the local selections file; every fallible gathering degrades to
    report data, never a traceback. Only the CLI calls this; tests
    inject ProfileState data instead.
    """
    now = time.time()
    if resolved is None:
        return ProfileState(
            parsed={},
            error=settings_error or "settings did not resolve",
            sources={},
            shadowed={},
            selections=None,
            selections_error=None,
            committed={},
            now=now,
        )
    try:
        pool = accounts.providers()
    except (accounts.AccountsError, paths.PathError) as err:
        return ProfileState(
            parsed={},
            error=str(err),
            sources={},
            shadowed={},
            selections=None,
            selections_error=None,
            committed={},
            now=now,
        )
    try:
        parsed = profiles.validate(resolved.profiles, pool)
    except settings.SettingsError as err:
        return ProfileState(
            parsed={},
            error=str(err),
            sources=dict(resolved.profile_sources),
            shadowed=dict(resolved.profile_shadowed),
            selections=None,
            selections_error=None,
            committed=dict(resolved.profile_committed),
            now=now,
        )
    try:
        selections: profiles.Selections | None = profiles.load_selections()
        selections_error = None
    except (profiles.ProfileError, paths.PathError) as err:
        selections, selections_error = None, str(err)
    return ProfileState(
        parsed=parsed,
        error=None,
        sources=dict(resolved.profile_sources),
        shadowed=dict(resolved.profile_shadowed),
        selections=selections,
        selections_error=selections_error,
        committed=dict(resolved.profile_committed),
        now=now,
    )


def load_timer_state() -> str:
    """The live drive timer state for the report: the vocabulary the
    timer row reads, or `unreachable: ...` when the manager cannot
    be asked. Only the CLI calls this; tests never call this."""
    try:
        return drivestate.timer_state()
    except units.Unreachable as err:
        return f"unreachable: {err}"


def load_drive_unit_stale():
    """Why the installed pass units cannot report a dying loop, or None.

    Only the CLI calls this; tests inject the reading. The verdict
    lives in `drivestate` beside the unit names, never through the
    module that launches agents.
    """
    try:
        return drivestate.failure_hook_problem()
    except (OSError, ValueError):
        return None


def read_hub_token() -> str | None:
    """This host's hub token, read at call time. None when it cannot be read.

    The value is never logged or stored: callers pass it to the probe
    and drop it. Only the CLI calls this; tests never call this.
    """
    try:
        path = paths.hub_token_path()
    except paths.PathError:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError:
        return None
    return token or None


def load_hub_auth(url: str | None) -> HubAuth | None:
    """The hub-token reading for the live report, or None without a hub.

    Only the CLI calls this; tests inject HubAuth data. The detail
    names the file and the problem, never the token value.
    """
    if not url:
        return None
    try:
        path = paths.hub_token_path()
    except paths.PathError as err:
        return HubAuth("bad", str(err))
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return HubAuth(
            "missing",
            f"no hub token at {path}: install the token the operator minted for this host",
        )
    except OSError as err:
        return HubAuth("bad", f"hub token at {path} cannot be read: {err}")
    if mode & 0o077:
        return HubAuth(
            "bad",
            f"hub token at {path} is readable beyond its owner: make it owner-only",
        )
    try:
        with open(path, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError as err:
        return HubAuth("bad", f"hub token at {path} cannot be read: {err}")
    if not token:
        return HubAuth(
            "bad",
            f"hub token at {path} is empty: install the token the operator minted",
        )
    return HubAuth("ok", "this host's hub token is present and owner-only")


def _close_quietly(err) -> None:
    """Close an error response, swallowing a failure to close it.

    The probe reports a failed hub as data; a close that raises must not
    turn that report into a traceback.
    """
    try:
        err.close()
    except Exception:  # noqa: BLE001 - closing report data is best effort
        pass


def _typed_version_refusal(err: urllib.error.HTTPError) -> HubProbe | None:
    """A typed version refusal carried on an HTTP error, or None.

    An older hub refuses with a typed body carrying its versions; that
    refusal runs through `hub.check_version` so a real mismatch fails
    instead of warning as unreachable. An absent or unreadable body is
    None, and the caller keeps the unreachable warning.
    """
    try:
        raw = err.read()
    except Exception:  # noqa: BLE001 - an unreadable error body is report data
        return None
    try:
        body = json.loads(raw.decode("utf-8"))
        api, schema = body["api"], body["schema_version"]
        if (
            isinstance(api, bool)
            or not isinstance(api, int)
            or isinstance(schema, bool)
            or not isinstance(schema, int)
        ):
            return None
    except (ValueError, UnicodeDecodeError, KeyError, TypeError, AttributeError):
        return None
    try:
        hub.check_version(api, schema)
    except hub.HubVersionError as version_err:
        return HubProbe("version-mismatch", str(version_err), hub_api=api, hub_schema=schema)
    return None


def _serve_health_reader(addr, timeout):
    """The local `/v1/health` document from a loopback serve.

    The production health read behind `load_serve_snapshot_view`;
    tests inject `fetch` instead. Raises `OSError` when no server
    listens (or the read times out) and `ValueError` when the route
    answers wrongly, so the loader maps silence to no row and a wrong
    answer to a failing one, never a traceback.
    """
    import http.client
    import json as json_mod

    host, port = addr
    if ":" in str(host) and not str(host).startswith("["):
        host = f"[{host}]"
    conn = http.client.HTTPConnection(str(host), int(port), timeout=timeout)
    try:
        conn.request("GET", "/v1/health", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        status, raw = resp.status, resp.read(65536)
    finally:
        conn.close()
    if status != 200:
        raise ValueError(f"serve health answered HTTP {status}")
    try:
        payload = json_mod.loads(raw.decode("utf-8"))
    except ValueError as err:
        raise ValueError(f"serve health is not JSON: {err}") from err
    if not isinstance(payload, dict):
        raise ValueError("serve health is not a JSON object")
    return payload


def load_serve_snapshot_view(resolved, fetch=None):
    """The serve-snapshot reading, or None without a local server.

    Probes the loopback `/v1/health` the resolved `serve.bind` and
    `serve.port` name: refusal or timeout reads None (no row, like an
    unconfigured hub), a wrong answer returns the exception (a failing
    row). Only the CLI calls this with the default reader; tests pass
    `fetch` or inject the view directly.
    """
    if resolved is None:
        return None
    try:
        addr = (resolved["serve.bind"], resolved["serve.port"])
    except (KeyError, TypeError, ValueError):
        return None
    reader = fetch if fetch is not None else _serve_health_reader
    try:
        payload = reader(addr, SERVE_SNAPSHOT_TIMEOUT_S)
    except OSError:
        return None
    except Exception as err:  # noqa: BLE001 - a wrong answer is report data, never a traceback
        return err
    if isinstance(payload, Exception):
        return payload
    if not isinstance(payload, dict):
        return ValueError("serve health is not a JSON object")
    error = payload.get("snapshot_error")
    return ServeSnapshot(
        build_s=_as_float(payload.get("snapshot_build_s")),
        age_s=_as_float(payload.get("snapshot_age_s")),
        error=error if error is None or isinstance(error, str) else str(error),
    )


def load_dashboard_api_unit(run=None) -> str:
    """The dashboard API unit state for the report. Total, never raises.

    Only production calls this with the real run seam (None takes it);
    tests pass a fake or inject the `DashboardApi` view directly.
    """
    query = run if run is not None else dashboardapi.production_run
    return dashboardapi.unit_state_for(query)


def dashboard_api_has_client(env: Mapping[str, str] | None = None) -> bool:
    """Whether a dashboard client saved a copy on this host.

    Only production calls this; tests pass the boolean into
    `load_dashboard_api_view` directly.
    """
    return dashboardapi.has_client_copy(env)


def load_dashboard_api_view(resolved, unit="unknown", has_client=False, fetch=None):
    """The dashboard API reading, or None without an address to probe.

    Installed means the API unit is known to systemd (or its state is
    unknown because the manager cannot be reached) or a dashboard
    client saved a copy: then the loopback `serve.bind` and
    `serve.port` are probed with the existing read timeout, and
    refusal, timeout or a wrong answer reads down (either leaves
    clients on stale numbers). Otherwise the view reads not-installed
    and nothing is probed. None means no reading (no settings, or no
    usable address): no row. Only the CLI calls this with the default
    reader; tests pass `fetch` or inject the view directly.
    """
    if resolved is None:
        return None
    try:
        bind, port = resolved["serve.bind"], resolved["serve.port"]
    except (KeyError, TypeError, ValueError):
        return None
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or port < 1
        or port > 65535
        or not isinstance(bind, str)
        or not bind
    ):
        return None
    if not dashboardapi.is_installed(unit, has_client):
        return DashboardApi(
            status="not-installed",
            addr="",
            detail="no dashboard api unit is installed and no client saved a copy",
            unit=unit if isinstance(unit, str) else "unknown",
        )
    addr = dashboardapi.format_addr(bind, port)
    reader = fetch if fetch is not None else dashboardapi.probe_health
    try:
        payload = reader((bind, port), dashboardapi.READ_TIMEOUT_S)
    except OSError as err:
        return DashboardApi(status="down", addr=addr, detail=f"unreachable: {err}", unit=str(unit))
    except Exception as err:  # noqa: BLE001 - a wrong answer is report data, never a traceback
        return DashboardApi(
            status="down", addr=addr, detail=f"answered wrongly: {err}", unit=str(unit)
        )
    if not isinstance(payload, dict):
        return DashboardApi(
            status="down",
            addr=addr,
            detail="answered wrongly: health is not a JSON object",
            unit=str(unit),
        )
    return DashboardApi(status="ok", addr=addr, detail=f"answers at {addr}", unit=str(unit))


def load_hub_probe(url: str | None, token: str | None) -> HubProbe | None:
    """Probe the hub's version route once, or None without a hub.

    One GET of `/v1/version` with the host token: unreachable, refused
    (401), and version-mismatched hubs each map to their row. A failed
    probe is report data, never a traceback. Only the CLI calls this;
    tests inject HubProbe data instead.
    """
    if not url:
        return None
    target = url.rstrip("/") + "/v1/version"
    request = urllib.request.Request(target, headers={"Accept": "application/json"})
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status = response.status
            raw = response.read(65536)
    except urllib.error.HTTPError as err:
        # HTTPError subclasses tempfile._TemporaryFileWrapper: an unclosed
        # one warns at collection and leaks the response's file. The typed
        # refusal reads the body first, then the handle closes either way;
        # a close that fails is report data too, never a traceback.
        try:
            if err.code == 401:
                return HubProbe(
                    "unauthorized", f"the hub at {url} refused this host's token (HTTP 401)"
                )
            refusal = _typed_version_refusal(err)
            if refusal is not None:
                return refusal
            return HubProbe("unreachable", f"the hub at {url} answered HTTP {err.code}")
        finally:
            _close_quietly(err)
    except Exception as err:  # noqa: BLE001 - a failed probe is report data, never a traceback
        return HubProbe("unreachable", f"the hub at {url} cannot be reached: {err}")
    if status != 200:
        return HubProbe("unreachable", f"the hub at {url} answered HTTP {status}")
    try:
        body = json.loads(raw.decode("utf-8"))
        api, schema = body["api"], body["schema_version"]
        if (
            isinstance(api, bool)
            or not isinstance(api, int)
            or isinstance(schema, bool)
            or not isinstance(schema, int)
        ):
            raise ValueError("hub version reply holds non-integer versions")
    except (ValueError, UnicodeDecodeError, KeyError, TypeError, AttributeError) as err:
        return HubProbe(
            "unreachable", f"the hub at {url} answered an unreadable version reply: {err}"
        )
    try:
        hub.check_version(api, schema)
    except hub.HubVersionError as err:
        return HubProbe("version-mismatch", str(err), hub_api=api, hub_schema=schema)
    return HubProbe("ok", f"the hub answers at {url}", hub_api=api, hub_schema=schema)


def _production_hub_url(resolved: settings.Resolved | None) -> str:
    """The resolved `hub.url`, or "" when unset or unreadable (single-host)."""
    if resolved is None:
        return ""
    try:
        return str(resolved["hub.url"])
    except KeyError:
        return ""


def load_lane_unmarked(*, list_fn, run) -> tuple[str, ...] | None:
    """Live agent units whose launch env lacks the lane switch, None when unreadable.

    Best effort over the registered projects' live units: an unreadable
    registry, listing or show reads as no reading (no extra row), never
    a traceback. Only the CLI calls this; tests inject names instead.
    """
    try:
        registered = projects.load_all()
    except (projects.ProjectsError, paths.PathError, settings.SettingsError, OSError):
        return None
    names: list[str] = []
    for prefix in sorted({entry.unit_prefix for entry in registered}):
        try:
            listed = list_fn(prefix)
        except units.Unreachable:
            continue
        for unit, active, _sub in listed:
            if active in units.LIVE_STATES:
                names.append(unit)
    if not names:
        return ()

    # The units seam takes a timeout the doctor's run seam does not
    # carry (it caps itself): adapt at this boundary only.
    def adapted(argv, timeout):
        return run(argv)

    try:
        envs = units.unit_environments(names, run=adapted)
    except units.Unreachable:
        return None
    return tuple(lane.unmarked_units(envs))


def load_lane_readiness(resolved, registry_rows, *, env=None, now=None):
    """The test-lane readiness reading, or None when it cannot be built.

    The slot count and caps come from the resolved host settings, the
    live count from the registry rows, the load live, and the waits
    from the last day of lane journal rows. A broken setting reads as
    no row, never a traceback; an empty journal reads as a quiet lane.
    Only the CLI calls this; tests inject `lane.Capacity` data instead.
    """
    if resolved is None:
        return None
    try:
        slots, _ = lane.resolve_lane("tests", resolved)
        total_cap = resolved["admission.total_cap"]
        max_load_factor = admission.check_load_factor(resolved["admission.max_load_factor"])
    except (settings.SettingsError, lane.LaneError, admission.LimitsError):
        return None
    if isinstance(total_cap, bool) or not isinstance(total_cap, int) or total_cap < 0:
        return None
    live = sum(1 for _, state in (registry_rows or ()) if state == registry.LIVE)
    moment = time.time() if now is None else now
    stats = lane.day_stats(lane.read_journal(env), now=moment)
    return lane.Capacity(
        slots=slots,
        runs=stats["runs"],
        max_wait_s=stats["max_wait_s"],
        max_concurrent=stats["max_concurrent"],
        load_per_cpu=pressure.production_read().load_per_cpu,
        max_load_factor=max_load_factor,
        total_cap=total_cap,
        live=live,
    )


def load_registry_rows(prefix, registry_cfg):
    """`(rows, error)`: the registry entries with their liveness.

    Judged with the unit trees (`registry.host_trees`), the reading the
    dashboard and the cap count use, so an agent busy past
    `registry.stale_s` reads live here too. An unreadable registry is
    `((), error)`, never a traceback.
    """
    try:
        rows = registry.visible(time.time(), cfg=registry_cfg, trees=registry.host_trees(prefix))
    except (paths.PathError, settings.SettingsError, registry.RegistryError) as err:
        return (), str(err)
    return rows, None


def production_env() -> Env:
    """The live environment. Only the CLI calls this; tests never call this.

    Every fallible gathering degrades to report data: a broken host config
    or an unusable state dir is a failing row, never a traceback.
    """
    resolved, settings_error = _production_settings()
    try:
        registered_roots = [project.root for project in projects.load_all()]
    except projects.ProjectsError:
        registered_roots = None
    if resolved is not None:
        prefix = str(resolved["agents.unit_prefix"])
        try:
            registry_cfg = registry.config(resolved)
        except settings.SettingsError as err:
            settings_error = str(err)
            registry_cfg = registry.default_config()
        try:
            _, max_time_s = launch.max_time_for(resolved)
        except launch.LaunchError:
            max_time_s = None
        try:
            _, reviewer_max_time_s = launch.max_time_for(resolved, reviewer=True)
        except launch.LaunchError:
            reviewer_max_time_s = None
        if reviewer_max_time_s == max_time_s:
            reviewer_max_time_s = None
    else:
        prefix = str(settings.REGISTRY["agents.unit_prefix"].default)
        registry_cfg = registry.default_config()
        max_time_s = None
        reviewer_max_time_s = None
    try:
        account_problems = accounts.check()
    except (paths.PathError, accounts.AccountsError) as err:
        account_problems = [str(err)]
    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        user = "unknown"
    registry_rows, registry_error = load_registry_rows(prefix, registry_cfg)
    dep_results, deps_error = load_dep_results()
    prompts_invalid, prompts_stale, prompts_error = load_prompts_state()
    disk_pressure = load_disk_pressure(resolved)
    resource_readings = load_resource_readings(
        resolved, list_fn=production_list_fn, run=production_run
    )
    lane_readiness = load_lane_readiness(resolved, registry_rows)
    lane_unmarked = load_lane_unmarked(list_fn=production_list_fn, run=production_run)
    board_sites, board_error = load_board_sites(settings_error, git=production_git)
    # The push readings, gathered once per report: one SSH probe and one
    # `gh` login check feed every site, so neither runs per repo. Both
    # degrade to False on failure (never a traceback); a wrong-False
    # only pessimizes the row, never blocks the report.
    push_probe = (pushenv.default_ssh_probe(), pushenv.default_gh_login())
    repo_sites = load_repo_sites(
        settings_error,
        git=production_git,
        tracker_factory=production_tracker_factory,
        push_probe=push_probe,
    )
    project_problems, project_policies = load_project_report()
    repo_maps = load_repo_maps(git=production_git)
    operator_problems = load_operator_problems(git=production_git)
    hold_label_problems = load_hold_label_problems(git=production_git)
    area_sites = load_area_report()
    merge_auto_sites = load_merge_auto_report()
    timer_state = load_timer_state()
    try:
        freeze_max_age_s = (
            resolved["freeze.max_age_s"] if resolved is not None else freeze.DEFAULT_MAX_AGE_S
        )
    except KeyError:
        freeze_max_age_s = freeze.DEFAULT_MAX_AGE_S
    try:
        pause_max_age_s = (
            resolved["pause.max_age_s"] if resolved is not None else pause.DEFAULT_MAX_AGE_S
        )
    except KeyError:
        pause_max_age_s = pause.DEFAULT_MAX_AGE_S
    try:
        held_label = resolved["board.hold_label"] if resolved is not None else hold.HOLD_LABEL
    except KeyError:
        held_label = hold.HOLD_LABEL
    if not isinstance(held_label, str):
        held_label = hold.HOLD_LABEL
    try:
        held_max_age_s = (
            resolved["board.hold_max_age_s"]
            if resolved is not None
            else hold.DEFAULT_HOLD_MAX_AGE_S
        )
    except KeyError:
        held_max_age_s = hold.DEFAULT_HOLD_MAX_AGE_S
    try:
        worker_stalled_max_age_s = boardsweep.claimed_max_age_limit()
    except settings.SettingsError:
        worker_stalled_max_age_s = boardsweep.DEFAULT_CLAIMED_MAX_AGE_S
    hub_url = _production_hub_url(resolved)
    hub_token = read_hub_token() if hub_url else None
    hub_auth = load_hub_auth(hub_url)
    hub_probe = load_hub_probe(hub_url, hub_token)
    serve_snapshot_view = load_serve_snapshot_view(resolved)
    dashboard_api_view = load_dashboard_api_view(
        resolved, load_dashboard_api_unit(), dashboard_api_has_client()
    )
    hygiene_error, hygiene_uncovered, hygiene_shadowed = load_hygiene_view(settings_error)
    hygiene_root_owned = load_root_owned_view(settings_error)
    profile_state = load_profile_state(resolved, settings_error)
    try:
        from korapy.github import transport as ghtransport

        github_transport = ghtransport.transport_name(resolved) if resolved is not None else None
    except (KeyError, settings.SettingsError, ValueError):
        github_transport = None
    try:
        from korapy.github import budget as ghbudget

        pacer_charged_view = ghbudget.charged_totals()
        github_budget_view = ghbudget.load()
    except Exception:
        pacer_charged_view = None
        github_budget_view = None
    worker_stalled_pulls = load_worker_stalled_pulls(
        store.open_store,
        production_tracker_factory,
        max_age_s=worker_stalled_max_age_s,
        now=time.time(),
    )
    worker_stalled_hold_labels = load_worker_stalled_hold_labels(git=production_git)
    return Env(
        dep_results=dep_results,
        deps_error=deps_error,
        account_problems=account_problems,
        settings_error=settings_error,
        state_error=check_state_dirs(),
        tui_saved_copy_error=check_tui_saved_copy(),
        user=user,
        unit_prefix=prefix,
        run=production_run,
        list_fn=production_list_fn,
        reader_errors=load_readers(),
        registry_rows=registry_rows,
        registry_error=registry_error,
        max_time_s=max_time_s,
        reviewer_max_time_s=reviewer_max_time_s,
        prompts_invalid=prompts_invalid,
        prompts_stale=prompts_stale,
        prompts_error=prompts_error,
        disk=disk_pressure,
        lane_readiness=lane_readiness,
        lane_unmarked=lane_unmarked,
        resource_readings=resource_readings,
        board_sites=board_sites,
        board_fetch=production_board_fetch,
        board_open_store=store.open_store,
        board_items=production_board_issue_refs,
        board_error=board_error,
        repo_sites=repo_sites,
        project_problems=project_problems,
        project_policies=project_policies,
        operator_problems=operator_problems,
        hold_label_problems=hold_label_problems,
        area_sites=area_sites,
        merge_auto_sites=merge_auto_sites,
        timer_state=timer_state,
        drive_unit_stale=load_drive_unit_stale(),
        pass_view=load_pass_view(),
        day_cap_view=load_day_cap_view(resolved),
        starvation_view=load_starvation_view(),
        read_starvation_view=load_read_starvation_view(),
        pacer_starvation_view=load_pacer_starvation_view(),
        freeze_view=load_freeze_view(resolved),
        freeze_max_age_s=freeze_max_age_s,
        pause_view=load_pause_view(resolved),
        pause_max_age_s=pause_max_age_s,
        held_label=held_label,
        held_max_age_s=held_max_age_s,
        worker_stalled_max_age_s=worker_stalled_max_age_s,
        worker_stalled_pulls=worker_stalled_pulls,
        worker_stalled_hold_labels=worker_stalled_hold_labels,
        journal_tail=load_journal_tail(),
        repo_maps=repo_maps,
        backfill_view=load_backfill_view(roots=registered_roots),
        triage_release_view=load_triage_release_view(roots=registered_roots),
        hub_url=hub_url or None,
        hub_auth=hub_auth,
        hub_probe=hub_probe,
        serve_snapshot_view=serve_snapshot_view,
        dashboard_api_view=dashboard_api_view,
        profile_state=profile_state,
        quota_view=load_quota_view(resolved),
        github_transport=github_transport,
        pacer_charged_view=pacer_charged_view,
        github_budget_view=github_budget_view,
        merge_setup=load_merge_setup(),
        hygiene_error=hygiene_error,
        hygiene_uncovered=hygiene_uncovered,
        hygiene_shadowed=hygiene_shadowed,
        hygiene_root_owned=hygiene_root_owned,
    )


# ------------------------------------------------------------------- CLI


def cmd_doctor(args: argparse.Namespace, make_env: Callable[[], Env]) -> int:
    from korapy import doctorrecord

    checks = run_checks(make_env())
    try:
        doctorrecord.record_last_result(
            [{"name": c.name, "status": c.status, "detail": c.detail, "fix": c.fix} for c in checks]
        )
    except OSError as err:
        print(f"korapy doctor: cannot record the run for the dashboard: {err}", file=sys.stderr)
    sys.stdout.write(render(checks, json_mode=args.json))
    return exit_code(checks)


def add_parser(sub, make_env: Callable[[], Env]) -> None:
    """Register `korapy doctor` on the top-level subparsers."""
    parser = sub.add_parser(
        "doctor",
        help="health report for the core's own prerequisites (records the run for the dashboard)",
    )
    parser.add_argument("--json", action="store_true", help="one JSON document on stdout")
    parser.set_defaults(func=functools.partial(cmd_doctor, make_env=make_env))


def run_verb(argv: Sequence[str], make_env: Callable[[], Env]) -> int:
    """Parse and run `doctor` with the given environment. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="korapy")
    sub = parser.add_subparsers(dest="command", required=True)
    add_parser(sub, make_env)
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as err:
        return OK if err.code == 0 else USAGE
    return args.func(args)
