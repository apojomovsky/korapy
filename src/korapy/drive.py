"""`korapy drive`: one dispatch pass over the board store.

Each pass syncs the board store from the tracker, releases
provably-dead claims, joins every registered project's eligibility
requests to the store rows, runs the section 3 gate order over the
candidates, claims the proceeding ones through the store transaction,
hands the starts to the existing launch path, drains the mirror
backlog, releases held low tickets through the backfill into the
slots the pass's proceeding rows leave free, and prints the verdict
table.
In hub mode (`hub.url` set)
the pass reconciles with the hub first and each fresh claim is
proposed to the hub before the store adopts the receipt's epoch;
with no hub configured the pass makes zero hub calls.
`--plan` is the dry run: it holds no lock and writes nothing, running
no sync, hub contact, claim, mirror or launch. The non-plan pass holds the
single-instance lock (exit 2 when another pass holds it).

Exit codes: 0 completed, 2 another pass holds the lock, 3 the tracker,
the hub, or live host state (units or the registry) could not be
reached, 4 the store could not be read, the lock could not be set up,
or a project failed to load. A full host that starts nothing routine
is still 0: saturation is routine dispatch state, not an error.
"""

import argparse
import hashlib
import io
import json
import math
import os
import socket
import sqlite3
import sys
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from korapy import (
    accounts,
    admission,
    backfill,
    board,
    boardsweep,
    boardstatus,
    cmdtext,
    dashboardapi,
    disk,
    eligibility,
    forge,
    freeze,
    gc,
    hold,
    host_ledger,
    hygiene,
    launch,
    mirror,
    needsyou,
    paths,
    pause,
    pipeline,
    pressure,
    profiles,
    projects,
    prompts,
    push,
    quota,
    quota_ledger,
    quotacli,
    registry,
    research,
    reviewrecord,
    settings,
    starve,
    sync,
    trackers,
    triagerelease,
    units,
    worktrees,
)
from korapy import drivestate, repomaps, syncli
from korapy import tracker as iface
from korapy.ordering import GateInput, milestone_suffix, milestone_title, order
from korapy.eligibility import (
    MERGED_SINCE_HORIZON_DAYS,
    MERGED_SINCE_MAX_DAYS,
    LinkedPull,
    claim_starts,
    merged_since_for,
)

OK, NO, RACE, UNREACHABLE, USAGE = 0, 1, 2, 3, 4

#: Stages 1 and 2 of the drive split: the host-state helpers live in
#: `korapy.drivestate` and the repo-map helpers in `korapy.repomaps`.
#: `drive` re-exports the same objects, so existing readers keep
#: working while importers move to the new homes.
LOCK_NAME = drivestate.LOCK_NAME
LockHeld = drivestate.LockHeld
LockError = drivestate.LockError
lock_path = drivestate.lock_path
check_lock = drivestate.check_lock
drive_lock = drivestate.drive_lock
DRIVE_DIRNAME = drivestate.DRIVE_DIRNAME
JOURNAL_NAME = drivestate.JOURNAL_NAME
JOURNAL_ARCHIVE_PREFIX = drivestate.JOURNAL_ARCHIVE_PREFIX
JOURNAL_MAX = drivestate.JOURNAL_MAX
ARCHIVE_KEEP_DAYS = drivestate.ARCHIVE_KEEP_DAYS
PAUSE_NAME = drivestate.PAUSE_NAME
HARD_PAUSE_NAME = drivestate.HARD_PAUSE_NAME
DAY_NAME = drivestate.DAY_NAME
JournalError = drivestate.JournalError
#: The drive's own limit skip codes, through `drivestate`, the one
#: owner of that vocabulary.
DAY_CAP_CODE = drivestate.DAY_CAP_CODE
QUOTA_CODE = drivestate.QUOTA_CODE
drive_dir = drivestate.drive_dir
journal_path = drivestate.journal_path
pause_path = drivestate.pause_path
hard_pause_path = drivestate.hard_pause_path
day_path = drivestate.day_path
starve_path = drivestate.starve_path
backfill_day_path = drivestate.backfill_day_path
triage_release_day_path = drivestate.triage_release_day_path
starve_state_path = drivestate.starve_state_path
dashboard_api_state_path = drivestate.dashboard_api_state_path
read_starvation_path = drivestate.read_starvation_path
pacer_starvation_path = drivestate.pacer_starvation_path
log_event = drivestate.log_event
pause_reason = drivestate.pause_reason
read_day_count = drivestate.read_day_count
write_day_count = drivestate.write_day_count
drive_status = drivestate.drive_status
TIMER_NAME = drivestate.TIMER_NAME
SERVICE_NAME = drivestate.SERVICE_NAME
FAIL_SERVICE_NAME = drivestate.FAIL_SERVICE_NAME
TIMER_KORAPY_BIN = drivestate.TIMER_KORAPY_BIN
TIMER_TIMEOUT_S = drivestate.TIMER_TIMEOUT_S
timer_state = drivestate.timer_state
production_repo_maps = repomaps.production_repo_maps
resolved_entries = repomaps.resolved_entries
is_project_maps = repomaps.is_project_maps
tracker_key = repomaps.tracker_key
project_tracker_key = repomaps.project_tracker_key
area_configs_for = repomaps.area_configs_for
entry_for_claim = repomaps.entry_for_claim
status_live_keys = repomaps.status_live_keys
production_orphan_inputs = repomaps.production_orphan_inputs
production_stuck_inputs = repomaps.production_stuck_inputs
degraded_live_units = repomaps.degraded_live_units
production_status_live_keys = repomaps.production_status_live_keys
_HolderClaim = repomaps._HolderClaim
_holder_claim = repomaps._holder_claim
_entry_project = repomaps._entry_project
_resolved_maps = repomaps._resolved_maps

settings.register(
    "drive.agent_host",
    str,
    "",
    "display name for the host segment of minted agent ids (empty hashes the hostname)",
)

settings.register(
    "drive.fix_round_threshold",
    str,
    reviewrecord.DEFAULT_FIX_THRESHOLD,
    "lowest review finding severity that still opens a fix round "
    "(high, normal or low): an approving review below it is merge-ready",
    check=reviewrecord.check_threshold,
)


def _positive_calls(value):
    """One configured pulls budget for the settings layer.

    Takes the parsed value; anything but a positive integer raises
    ValueError, so the settings layer reports the failure naming the
    file and key. Zero would silently refuse every start, so it is a
    configuration error, not a quiet disable.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"must be a positive integer, not {value!r}")
    return value


#: Default cap on the GitHub calls one pass spends listing open pulls
#: plus recently updated closed pulls: one listing per repository, so a
#: handful of repositories cost a handful of calls. Tickets past the
#: cap fail closed.
DEFAULT_PULLS_MAX_CALLS = 20

settings.register(
    "drive.pulls_max_calls",
    int,
    DEFAULT_PULLS_MAX_CALLS,
    "max GitHub calls one pass spends listing open pulls plus recently "
    "updated closed pulls (tickets past the cap fail closed; the "
    "no-checks repair shares what the listing leaves)",
    check=_positive_calls,
)

#: Default cap on the REST calls one pass spends through its trackers:
#: about six passes an hour (the 5-minute gap waits after each
#: ~6-7 minute pass) may spend some 1800 calls an hour between them,
#: about half of what refills between passes (60 points a minute, or
#: 3600 an hour). A pass past its budget stops its loop reads early
#: and leaves the rest for the next pass, while agent and forge-action
#: calls keep spending the bucket's reserved share.
DEFAULT_REST_MAX_CALLS = 300

settings.register(
    "drive.rest_max_calls",
    int,
    DEFAULT_REST_MAX_CALLS,
    "max REST calls one pass spends through its trackers (loop reads "
    "and writes; agent and forge-action calls draw the reserved share "
    "instead; the rest carries to the next pass)",
    check=_positive_calls,
)

#: The default sync position: with no stated order every project
#: ties, and ties keep the registration order.
DEFAULT_SYNC_ORDER = 0

settings.register(
    "drive.sync_order",
    int,
    DEFAULT_SYNC_ORDER,
    "this project's position in the pass's sync order (lower syncs "
    "first; ties and the default 0 keep the registration order)",
)

settings.register(
    "drive.area_prefix",
    str,
    "",
    'label prefix naming ticket areas for the area lock (empty means off; for example "area:")',
)

settings.register(
    "drive.area_hold_until_merged",
    bool,
    True,
    "area lock holds through the merge window: an open linked pull "
    "on another ticket keeps overlapping areas locked",
)

settings.register(
    "drive.area_fail_open",
    bool,
    False,
    "area lock reads claim-held areas only during a pulls outage: "
    "unreadable linked pulls stop holding other tickets",
)


def _check_area_cap(value):
    """One per-area limit for the settings layer: a positive integer."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"must be a positive integer, not {value!r}")
    return value


def _check_area_caps(value):
    """One per-area override table for the settings layer.

    Takes the parsed table; keys must be non-empty area labels and
    every value a positive integer. Key placement under the lock
    prefix is checked later by the area resolver, which knows the
    prefix; here only the shape is checked, so the settings layer
    reports the failure naming the file and key.
    """
    if not isinstance(value, dict):
        raise ValueError(f"must be a table of area labels to limits, not {value!r}")
    for label, limit in value.items():
        if not isinstance(label, str) or not label:
            raise ValueError(f"area cap key must be a non-empty area label, not {label!r}")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"area cap for {label!r} must be a positive integer, not {limit!r}")
    return dict(value)


settings.register(
    "drive.area_cap",
    int,
    1,
    "workers that may run at once in one label area (1 keeps the single lane)",
    check=_check_area_cap,
)

settings.register(
    "drive.area_caps",
    dict,
    {},
    "per-area worker limits by full area label, winning over drive.area_cap "
    '(for example "area:ci" = 1 while the default is 2)',
    check=_check_area_caps,
)


def _nonnegative_int(value):
    """One configured reclaim bound for the settings layer.

    Takes the parsed value; anything but an integer of zero or more
    raises ValueError, so the settings layer reports the failure naming
    the file and key. Zero is a valid setting, not a configuration
    error: it disables the sweep for `max_paths` and sweeps every pass
    for `every_s`.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"must be an integer of zero or more, not {value!r}")
    return value


#: Seconds between automatic hygiene reclaim sweeps: about four sweeps
#: a day mop up what the after-ticket trigger misses (tickets finished
#: outside the loop, or released while the sweep was skipped).
DEFAULT_RECLAIM_EVERY_S = 6 * 3600

settings.register(
    "reclaim.every_s",
    int,
    DEFAULT_RECLAIM_EVERY_S,
    "seconds between automatic hygiene reclaim sweeps (0 sweeps every "
    "pass; a pass still reclaims right after a ticket ends)",
    check=_nonnegative_int,
)

#: Hygiene paths one pass reclaims at most: removals beyond the bound
#: wait for the next due sweep, so one pass never spends itself
#: deleting. Zero disables the sweep.
DEFAULT_RECLAIM_MAX_PATHS = 25

settings.register(
    "reclaim.max_paths",
    int,
    DEFAULT_RECLAIM_MAX_PATHS,
    "hygiene paths one pass reclaims at most (0 disables the sweep)",
    check=_nonnegative_int,
)

#: Max resumes of one failed worker run before the loop holds the
#: ticket for the maintainer.
DEFAULT_WORKER_RESUME_MAX = 3

settings.register(
    "drive.worker_resume_max",
    int,
    DEFAULT_WORKER_RESUME_MAX,
    "max resumes of one failed worker run (a run that ends failed or "
    "timed out) before the loop holds the ticket for the maintainer",
    check=_positive_calls,
)

#: Seconds a failed worker waits between resumes.
DEFAULT_WORKER_RESUME_BACKOFF_S = 600

settings.register(
    "drive.worker_resume_backoff_s",
    int,
    DEFAULT_WORKER_RESUME_BACKOFF_S,
    "seconds a failed worker waits between resumes (a resume inside the "
    "window waits for its next try instead)",
    check=_nonnegative_int,
)

#: First wait after a refused resume or launch, doubling each time.
REFUSED_BACKOFF_BASE_S = 60

#: Max wait after a refused resume or launch before retrying.
DEFAULT_REFUSED_BACKOFF_MAX_S = 900

settings.register(
    "drive.refused_backoff_max_s",
    int,
    DEFAULT_REFUSED_BACKOFF_MAX_S,
    "max seconds a refused resume or launch waits before retrying "
    "(0 disables the backoff; a freed slot or a new reason resets it)",
    check=_nonnegative_int,
)

#: Seconds a pull request with no check runs at all waits before the
#: loop asks its worker to merge the base branch. A fresh head resets
#: the wait, and 0 disables the repair.
DEFAULT_NO_CHECKS_GRACE_S = 1200

settings.register(
    "drive.no_checks_grace_s",
    int,
    DEFAULT_NO_CHECKS_GRACE_S,
    "seconds a pull request with no check runs at all waits before the "
    "loop resumes its worker to merge the base branch (0 disables the repair)",
    check=_nonnegative_int,
)

#: Seconds a ticket may sit in a waiting stage with no advance
#: before the coordinator wake treats it as stalled. Doc 22 owns the
#: name; the wake reads it through this same setting, never a second
#: copy.
DEFAULT_STAGE_AGE_S = 86400

settings.register(
    "drive.stage_age_s",
    int,
    DEFAULT_STAGE_AGE_S,
    "seconds a ticket may sit in a waiting stage with no advance before it counts as stalled",
    check=_positive_calls,
)

#: Seconds an answered ticket may sit without a followup before it
#: counts as needing attention again. The drive settles answers within
#: one pass, so only a refused close or resume ages here, and the
#: needs-you list names it once the window passes.
DEFAULT_ANSWERED_MAX_AGE_S = 86400

settings.register(
    "drive.answered_max_age_s",
    int,
    DEFAULT_ANSWERED_MAX_AGE_S,
    "seconds an answered ticket may sit without a close or resume before it counts as needing attention",
    check=_positive_calls,
)

#: Merge states that prove a check-less pull request waits on its
#: branch, not on CI: a conflict, a branch behind its base, or a merge
#: state GitHub has not computed yet. Anything else never qualifies.
NO_CHECKS_MERGE_STATES = frozenset({"dirty", "behind", "unknown"})


def no_checks_merge_due(
    check_count, merge_state, age_s, worker_live, *, grace_s=DEFAULT_NO_CHECKS_GRACE_S
) -> bool:
    """Whether a check-less pull request needs a merge-base resume. Pure.

    `check_count` is the check runs plus commit statuses on the head;
    only zero qualifies. `merge_state` is the forge merge state
    (`dirty`, `behind` or `unknown` qualify). `age_s` is the seconds
    since the head last changed, so a new head resets the grace period.
    `worker_live` is whether a worker unit still holds the ticket.
    `grace_s` is the configured wait (0 disables the repair). Anything
    unreadable fails closed.
    """
    if isinstance(grace_s, bool) or not isinstance(grace_s, (int, float)):
        return False
    if grace_s <= 0:
        return False
    if isinstance(check_count, bool) or not isinstance(check_count, int):
        return False
    if check_count != 0:
        return False
    if not isinstance(merge_state, str) or merge_state.lower() not in NO_CHECKS_MERGE_STATES:
        return False
    if isinstance(age_s, bool) or not isinstance(age_s, (int, float)):
        return False
    if age_s < grace_s:
        return False
    if worker_live is not True:
        return False
    return True


def no_checks_merge_message(repo, number) -> str:
    """The message a no-checks merge repair carries into the session. Pure."""
    return (
        f"{repo}#{number}: merge the base branch into your branch "
        "(never rebase a pushed branch), resolve conflicts keeping both "
        "sides' intent, run the checks, push, finish."
    )


def no_checks_candidates(rows, pr_info, live_set, now, *, grace_s=DEFAULT_NO_CHECKS_GRACE_S):
    """Check-less pull requests owed a merge-base resume. Pure.

    `rows` are the pass's ticket rows; `pr_info` maps
    `(repo, pr number)` to `(check count, merge state, head updated at)`,
    where the updated time is the linked pull's tracker `updated_at`
    (a push bumps it, so a new head resets the grace period); rows
    built without a tracker read carry no open pulls and never qualify.
    `live_set` holds the `(repo, ticket number)` keys with a live
    worker; `now` is the pass time. Returns
    `[(repo, number, holder, pr number)]` in sorted order.
    Anything unreadable fails closed.
    """
    if isinstance(grace_s, bool) or not isinstance(grace_s, (int, float)) or grace_s <= 0:
        return []
    live = set(live_set or ())
    info = pr_info if isinstance(pr_info, dict) else {}
    try:
        moment = float(now)
    except (TypeError, ValueError):
        return []
    due = []
    for row in rows or ():
        repo = getattr(row, "repo", "")
        number = getattr(row, "number", 0)
        holder = getattr(row, "agent", "")
        if not isinstance(repo, str) or not repo:
            continue
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        if not holder or not is_managed_agent(holder):
            continue
        pulls = getattr(row, "pulls", ()) or ()
        opened = eligibility.open_pulls(pulls)
        if len(opened) != 1:
            continue
        pr_number = getattr(opened[0], "number", 0)
        entry = info.get((repo, pr_number))
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            continue
        check_count, merge_state, updated_at = entry
        try:
            age = moment - float(updated_at)
        except (TypeError, ValueError):
            continue
        if no_checks_merge_due(
            check_count, merge_state, age, (repo, number) in live, grace_s=grace_s
        ):
            due.append((repo, number, holder, pr_number))
    return sorted(due)


def apply_no_checks_resumes(due, *, resume_one, events=None, now=0.0):
    """Resume every due check-less ticket through the resume seam.

    `due` is the `no_checks_candidates` list; `resume_one(repo, number,
    message)` is the existing worker-resume seam, which refuses (by
    raising) when the launch path rejects the resume. Returns
    `{"resumed": [...], "refused": [...]}`. A refused resume is never
    recorded and journals nothing; a success journals one event. The
    resume bounds (budget and backoff) live in the caller, which
    refuses through the same seam before launching.
    """
    resumed: list = []
    refused: list = []
    for repo, number, _holder, _pr_number in due or ():
        try:
            resume_one(repo, number, no_checks_merge_message(repo, number))
        except Exception as err:
            refused.append((repo, number, f"{err}"))
            continue
        resumed.append((repo, number))
        if events is not None:
            try:
                events.append(
                    {
                        "event": "no-checks-merge-resume",
                        "at": now,
                        "ticket": f"{repo}#{number}",
                    }
                )
            except Exception:
                pass
    return {"resumed": resumed, "refused": refused}


def _refusal_reason(err) -> str:
    """The refusal words for a seam error, never blank. Pure.

    A seam error with no message still names its class, so a
    refused send-back always says why instead of carrying an empty
    reason.
    """
    text = str(err).strip()
    return text if text else type(err).__name__


@dataclass(frozen=True)
class Sendback:
    """One send-back fix-round step: the move, the count, and what happened.

    `outcome` is `"resumed"` (the live session resumed through the
    resume seam), `"launched"` (no session to resume, so a fresh fix
    round launched), `"refused"` (held, past the restart budget, a
    failed launch, an empty payload, or an unusable counter or
    impossible event, with the reason naming why), `"attention"` (the
    record asks for no fixable work, or repeats the last two rounds'
    ask unchanged: no seam is called and the caller routes the ticket
    to the maintainer instead of spending another round), or `"noop"`
    (no fix-round event, or an approving record with no fixable work,
    so no seam was called). `message` is the resume text sent (""
    for a noop or attention); `reason` names a refusal or the
    attention ask ("" otherwise). `followups` carries the record's
    `unfixable` findings for the caller to file as follow-up tickets
    (one per finding, keyed by ticket and head like the review lows);
    it rides every outcome except the wait (event None) and refusals,
    which grade nothing or retry. `head` is the observed
    head the caller stores as the new stored head; `rounds` the new
    `fix_rounds`; `limit_fired` whether the new count runs past the
    max. `stamps` are the ticket's restart-budget stamps after the
    step. `notice` marks a resume that carried the push notice instead
    of findings: the round is not counted, and the caller records
    `UNPUSHED_NOTICE` as the last resume reason so the next resume
    with the same state counts.
    """

    repo: str
    number: int
    stage: str
    action: str
    head: object
    rounds: int
    limit_fired: bool
    outcome: str
    stamps: tuple
    message: str
    reason: str
    notice: bool = False
    followups: tuple = ()


def sendback_fix_round(
    repo,
    number,
    stage,
    event,
    *,
    record=None,
    failing_checks=(),
    refusal_cause="",
    decision_text="",
    stored_head=None,
    stored_rounds=0,
    observed_head=None,
    max_fix_rounds,
    resume_fn,
    launch_fn,
    stamps=(),
    now=0.0,
    local_ahead=None,
    local_dirty=False,
    last_reason="",
    previous_findings=(),
    earlier_findings=(),
) -> Sendback:
    """Order one send-back fix round through the resume seam. Pure dispatch.

    `stage` is the row's pipeline stage and `event` its derived event
    (None for a wait: a pending checks read derives no event, so the
    stage keeps waiting and no seam is called). The counter moves
    through `pipeline.advance_counted` on (stored head, stored
    rounds, observed head, event); only an event whose action orders
    a fix round (`request_fix_round`) resumes. The message comes from
    the one renderer (`prompts.sendback_message`): a record event
    carries the verdict plus the fixable finding lines, a checks
    event the failing check names, and a decision-cleared event after
    a refused merge the recorded refusal cause plus the clearing
    decision text (never empty instructions: an empty payload is
    refused with the renderer message as the reason, instead of
    resuming with nothing to say).

    Findings with the `unfixable` verdict never ride the resume: they
    are work the worker cannot do, so the step reports them in
    `followups` for the caller to file as follow-up tickets instead
    of sending them back. A record event with no fixable finding
    spends no round: an approving record is a noop (the ticket ships
    through the existing gate, since `reviewrecord.fix_wanted` reads
    False for it and `tickets.decide` stages it shipping, with its
    findings left in the record for the coordinator to file as
    issues) while a blocking or otherwise non-approving record raises
    `attention` (it needs a decision, not a round).
    `previous_findings` carries the fixable findings the
    last send-back resume delivered (what the worker was last asked
    to fix) and `earlier_findings` the ones the send-back before
    that delivered; when the current fixable findings repeat both
    asks unchanged, the step raises `attention` instead of sending
    the same findings back a third time, so a finding the worker
    cannot satisfy stops the loop early after two send-backs
    instead of spending the remaining rounds. A single repeat still
    resumes: one unchanged re-review spends its round, and only the
    second consecutive repeat raises. All three early returns (the
    unfixable-only noop and both attentions) keep the input stage
    with action `none` and the reset base (no round spent) and call
    no seam, so persisting them moves nothing; moving the row to
    `stuck` stays the caller's move, like the limit. Filing
    `followups` and threading the last two delivered asks into
    `previous_findings` and `earlier_findings` are the caller's moves
    too: `pipeline_sendback_step` below is that caller, filing each
    follow-up keyed by ticket and head, routing `attention` to
    `stuck` with the `needs-decision` label, and shifting each
    delivered ask into the history.

    `resume_fn(repo, number, message)` is the existing worker-resume
    seam and `launch_fn(repo, number, message)` the existing fresh
    fix-round launch; both are required and the step fails closed
    without them. An unusable counter (`stored_rounds`,
    `max_fix_rounds`) or an unknown or impossible stage/event pair
    refuses the row with the counter message as the reason instead of raising,
    so one bad row never aborts the pass; the refusal keeps the
    stored head and count, moving nothing. `local_ahead` is the
    worktree's unpushed count (None unreadable, so the resume behaves
    as today), `local_dirty` whether the tree also holds uncommitted
    work, and `last_reason` the previous resume's reason: when commits
    are ahead and the last resume was not already the push notice, the
    resume carries the notice instead of findings and the round is
    not counted (`notice` True, `rounds` the reset base), so the
    worker gets one resume to push before rounds accrue. A send-back
    resume reuses the live session and
    never consumes the restart budget (`restart_allowed`: only
    stop-plus-launch restarts and fresh launches count); a fix round
    that cannot resume launches fresh through `launch_fn` and records
    one budget unit like any fresh launch. A held ticket is refused
    without launching (a hold never falls back to a fresh start), and
    a launch past a spent budget is refused in the same step, so a
    refused row never sits ordered with no event. An unexpected seam
    failure is refused without launching, failing closed. Moving the
    row to `stuck` on the limit or on a budget refusal is the
    limit ticket's move, not this step's: this step only reports
    `limit_fired`.
    """
    if event is None:
        return Sendback(
            repo=repo,
            number=number,
            stage=stage,
            action="none",
            head=stored_head,
            rounds=stored_rounds,
            limit_fired=False,
            outcome="noop",
            stamps=tuple(stamps or ()),
            message="",
            reason="",
        )
    try:
        new_stage, action, new_rounds, limit_fired = pipeline.advance_counted(
            stage,
            event,
            stored_head=stored_head,
            stored_rounds=stored_rounds,
            observed_head=observed_head,
            max_fix_rounds=max_fix_rounds,
        )
    except ValueError as err:
        return Sendback(
            repo=repo,
            number=number,
            stage=stage,
            action="none",
            head=stored_head,
            rounds=stored_rounds,
            limit_fired=False,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message="",
            reason=_refusal_reason(err),
        )
    facts = record if isinstance(record, dict) else {}
    fixable = reviewrecord.fixable_findings(facts.get("findings"))
    followups = tuple(reviewrecord.unfixable_findings(facts.get("findings")))
    if action != "request_fix_round":
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="noop",
            stamps=tuple(stamps or ()),
            message="",
            reason="",
            followups=followups,
        )
    if event == "record_block" and isinstance(record, dict):
        base = 0 if observed_head != stored_head else stored_rounds
        if not fixable:
            verdict = str(facts.get("verdict") or "").strip() or "review"
            if reviewrecord.approves(record):
                return Sendback(
                    repo=repo,
                    number=number,
                    stage=stage,
                    action="none",
                    head=observed_head,
                    rounds=base,
                    limit_fired=base > max_fix_rounds,
                    outcome="noop",
                    stamps=tuple(stamps or ()),
                    message="",
                    reason="",
                    followups=followups,
                )
            return Sendback(
                repo=repo,
                number=number,
                stage=stage,
                action="none",
                head=observed_head,
                rounds=base,
                limit_fired=base > max_fix_rounds,
                outcome="attention",
                stamps=tuple(stamps or ()),
                message="",
                reason=(
                    f"{repo}#{number}: the {verdict} record carries no finding "
                    "the worker can fix; raising to attention instead of a fix round"
                ),
                followups=followups,
            )
        if (
            previous_findings
            and earlier_findings
            and reviewrecord.same_fixable_findings(previous_findings, fixable)
            and reviewrecord.same_fixable_findings(earlier_findings, fixable)
        ):
            return Sendback(
                repo=repo,
                number=number,
                stage=stage,
                action="none",
                head=observed_head,
                rounds=base,
                limit_fired=base > max_fix_rounds,
                outcome="attention",
                stamps=tuple(stamps or ()),
                message="",
                reason=(
                    f"{repo}#{number}: the review repeats the last two rounds' findings "
                    "unchanged; raising to attention instead of another fix round"
                ),
                followups=followups,
            )
    notice = None
    if action == "request_fix_round" and needs_push_notice(local_ahead, last_reason):
        notice = push_notice_message(repo, number, local_ahead, bool(local_dirty))
    if notice is not None:
        # The free push notice: the round is not counted, so the
        # reset base (no increment) rides the uncounted resume, and
        # the limit reads off that base. Refusals keep today's shape.
        base = 0 if observed_head != stored_head else stored_rounds
        try:
            resume_fn(repo, number, notice)
        except launch.HeldError as err:
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=new_rounds,
                limit_fired=limit_fired,
                outcome="refused",
                stamps=tuple(stamps or ()),
                message=notice,
                reason=_refusal_reason(err),
            )
        except launch.CapFull as err:
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=new_rounds,
                limit_fired=limit_fired,
                outcome="refused",
                stamps=tuple(stamps or ()),
                message=notice,
                reason=_refusal_reason(err),
            )
        except launch.LaunchError:
            pass
        except Exception as err:
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=new_rounds,
                limit_fired=limit_fired,
                outcome="refused",
                stamps=tuple(stamps or ()),
                message=notice,
                reason=_refusal_reason(err),
            )
        else:
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=base,
                limit_fired=base > max_fix_rounds,
                outcome="resumed",
                stamps=tuple(stamps or ()),
                message=notice,
                reason="",
                notice=True,
                followups=followups,
            )
        if not restart_allowed(list(stamps or ()), now=now):
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=new_rounds,
                limit_fired=limit_fired,
                outcome="refused",
                stamps=tuple(stamps or ()),
                message=notice,
                reason=f"restart budget spent ({RESTART_BUDGET} in 24h)",
            )
        try:
            launch_fn(repo, number, notice)
        except Exception as err:
            return Sendback(
                repo=repo,
                number=number,
                stage=new_stage,
                action=action,
                head=observed_head,
                rounds=new_rounds,
                limit_fired=limit_fired,
                outcome="refused",
                stamps=tuple(stamps or ()),
                message=notice,
                reason=_refusal_reason(err),
            )
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=base,
            limit_fired=base > max_fix_rounds,
            outcome="launched",
            stamps=tuple(record_restart(list(stamps or ()), now=now)),
            message=notice,
            reason="",
            notice=True,
            followups=followups,
        )
    try:
        if event == "checks_red":
            message = prompts.sendback_message(
                repo,
                number,
                verdict=str(facts.get("verdict") or "").strip(),
                findings=fixable,
                failing_checks=failing_checks,
            )
        elif event == "decision_cleared":
            message = prompts.sendback_message(
                repo,
                number,
                verdict=str(facts.get("verdict") or "").strip(),
                refusal_cause=refusal_cause,
                decision_text=decision_text,
            )
        else:
            message = prompts.sendback_message(
                repo,
                number,
                verdict=str(facts.get("verdict") or "").strip(),
                findings=fixable,
            )
    except ValueError as err:
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message="",
            reason=_refusal_reason(err),
        )
    try:
        resume_fn(repo, number, message)
    except launch.HeldError as err:
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message=message,
            reason=_refusal_reason(err),
        )
    except launch.CapFull as err:
        # A full host refuses at once: a fresh launch would hit the
        # same full slots, so there is no fallback to attempt.
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message=message,
            reason=_refusal_reason(err),
        )
    except launch.LaunchError:
        pass
    except Exception as err:
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message=message,
            reason=_refusal_reason(err),
        )
    else:
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="resumed",
            stamps=tuple(stamps or ()),
            message=message,
            reason="",
            followups=followups,
        )
    if not restart_allowed(list(stamps or ()), now=now):
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message=message,
            reason=f"restart budget spent ({RESTART_BUDGET} in 24h)",
        )
    try:
        launch_fn(repo, number, message)
    except Exception as err:
        return Sendback(
            repo=repo,
            number=number,
            stage=new_stage,
            action=action,
            head=observed_head,
            rounds=new_rounds,
            limit_fired=limit_fired,
            outcome="refused",
            stamps=tuple(stamps or ()),
            message=message,
            reason=_refusal_reason(err),
        )
    return Sendback(
        repo=repo,
        number=number,
        stage=new_stage,
        action=action,
        head=observed_head,
        rounds=new_rounds,
        limit_fired=limit_fired,
        outcome="launched",
        stamps=tuple(record_restart(list(stamps or ()), now=now)),
        message=message,
        reason="",
        followups=followups,
    )


def pipeline_sendback_step(
    store,
    repo,
    number,
    *,
    now,
    event,
    record=None,
    failing_checks=(),
    refusal_cause="",
    decision_text="",
    stored_head=None,
    observed_head=None,
    max_fix_rounds,
    resume_fn,
    launch_fn,
    ask_history,
    file_followup,
    tracker=None,
    stamps=(),
    local_ahead=None,
    local_dirty=False,
    last_reason="",
    out=None,
    err=None,
    events=None,
) -> Sendback:
    """Run one send-back step and settle its outcome. The loop's caller.

    Reads the stored pipeline row for the stage and `fix_rounds`,
    threads the last two delivered asks from `ask_history` into the
    dispatch, then settles the `Sendback`. Any event whose record
    carries unfixable findings files them through `file_followup`
    before dispatching (one call per finding, keyed by ticket and
    head), so a filing failure refuses the step with the stage kept
    before any resume fires; a free push-notice `record_block` pass
    files nothing, and the findings pass that follows files instead,
    so one unfixable set is never filed twice across the two passes.
    A wait (event None) files nothing, since no round is ordered.
    `result.followups` still ride the outcome for the caller's
    record, but the step never files the same set twice. An
    `attention` outcome moves the row to
    `stuck` with the `needs-decision` label for the maintainer, and
    any other executed outcome persists its stage and count. A
    delivered finding ask (a resumed or launched `record_block` that
    carried findings, never the free push notice) shifts into the
    history as the new `previous` ask behind the old one, so the
    second consecutive repeat of the same ask raises instead of
    sending the ticket back a third time.

    `ask_history` maps `(repo, number)` to `{"previous": [...],
    "earlier": [...]}` and is updated in place; `file_followup(repo,
    number, head, finding)` files one follow-up and returns its id
    (both are required, so a missing seam fails instead of silently
    dropping work). The filing seam must be idempotent on its key
    (the ticket, the head, and the finding's severity, location and
    text): a kept stage retries the same key on the next pass, so a
    second identical pass must not open a second follow-up. The
    history is process-local: a restart resets the repeat count, so
    the early stop may spend rounds after a restart rather than skip
    one. With no tracker, or when the label write fails, an
    attention keeps its stage for the next pass, like the merge
    step; a pre-dispatch filing failure refuses the step instead, so
    the next pass retries before any resume fires. A refusal writes
    nothing anywhere. A missing pipeline row is a caller bug and
    raises `ValueError`, like the merge step. `store` writes other
    than the label go through `store.pipeline_set`; anything
    store-shaped propagates to the caller, like the other sweeps.
    The calling loop derives the event per docs/22 section 1 from
    reads it already made (the review-record grade at the threshold
    for the observed head) and owns the pipeline row lifecycle,
    the persisted `ask_history`, the `file_followup` implementation,
    and the tracker. No in-tree pass applies pipeline stages yet:
    the coordinator flow still owns the mechanical send-back until
    the docs/22 section 6 migration retires it, so this step is the
    loop-owned settlement that migration calls, pinned by the
    settlement tests in `tests/test_sendback.py`.
    """
    if file_followup is None:
        raise TypeError("pipeline_sendback_step needs a follow-up seam")
    if ask_history is None:
        raise TypeError("pipeline_sendback_step needs an ask history")
    stored = store.pipeline_get(repo, number)
    if stored is None:
        raise ValueError(f"pipeline_sendback_step needs a pipeline row for {repo}#{number}")
    stage = stored["stage"]
    stored_rounds = stored["fix_rounds"]
    ref = f"{repo}#{number}"
    key = (repo, number)
    asks = ask_history.get(key) or {}
    previous = asks.get("previous", ())
    earlier = asks.get("earlier", ())
    prefiled: list = []
    prefiled_set = False
    if event is not None and isinstance(record, dict):
        pending = tuple(reviewrecord.unfixable_findings(record.get("findings")))
        if event == "record_block":
            fixable = reviewrecord.fixable_findings(record.get("findings"))
            repeat = (
                bool(previous)
                and bool(earlier)
                and reviewrecord.same_fixable_findings(previous, fixable)
                and reviewrecord.same_fixable_findings(earlier, fixable)
            )
            if pending and fixable and not repeat and needs_push_notice(local_ahead, last_reason):
                pending = ()
        if pending:
            try:
                prefiled = [
                    file_followup(repo, number, observed_head, finding) for finding in pending
                ]
            except Exception as problem:
                if err is not None:
                    print(f"{ref}: follow-up filing failed ({problem}); stage kept", file=err)
                return Sendback(
                    repo=repo,
                    number=number,
                    stage=stage,
                    action="none",
                    head=stored_head,
                    rounds=stored_rounds,
                    limit_fired=False,
                    outcome="refused",
                    stamps=tuple(stamps or ()),
                    message="",
                    reason=_refusal_reason(problem),
                )
            prefiled_set = True
    result = sendback_fix_round(
        repo,
        number,
        stage,
        event,
        record=record,
        failing_checks=failing_checks,
        refusal_cause=refusal_cause,
        decision_text=decision_text,
        stored_head=stored_head,
        stored_rounds=stored_rounds,
        observed_head=observed_head,
        max_fix_rounds=max_fix_rounds,
        resume_fn=resume_fn,
        launch_fn=launch_fn,
        stamps=stamps,
        now=now,
        local_ahead=local_ahead,
        local_dirty=local_dirty,
        last_reason=last_reason,
        previous_findings=previous,
        earlier_findings=earlier,
    )
    if result.outcome != "refused":
        if prefiled_set:
            result = replace(result, followups=())
            filed = list(prefiled)
        elif result.notice and event == "record_block":
            filed = []
        else:
            try:
                filed = [
                    file_followup(repo, number, result.head, finding)
                    for finding in result.followups
                ]
            except Exception as problem:
                if err is not None:
                    print(f"{ref}: follow-up filing failed ({problem}); stage kept", file=err)
                return result
    else:
        filed = []
    if result.outcome == "attention":
        if tracker is None:
            if err is not None:
                print(f"korapy drive: {ref}: {result.reason}; no tracker, stage kept", file=err)
            return result
        try:
            tracker.add_label(repo, number, iface.NEEDS_DECISION)
        except iface.TrackerError as problem:
            if err is not None:
                print(
                    f"korapy drive: {ref}: needs-decision write failed ({problem}); stage kept",
                    file=err,
                )
            return result
        routed = replace(result, stage="stuck", action="flag_stuck")
        store.pipeline_set(
            repo, number, "stuck", now=now, fix_rounds=result.rounds, stuck_head=result.head
        )
        if events is not None:
            events.append(
                {
                    "event": "sendback_attention",
                    "at": now,
                    "ticket": ref,
                    "cause": result.reason,
                    "followups": len(filed),
                }
            )
        if err is not None:
            print(f"korapy drive: {ref}: {result.reason}; moved to stuck", file=err)
        return routed
    if event is None or result.outcome == "refused":
        return result
    if result.stage != stage or result.rounds != stored_rounds:
        store.pipeline_set(
            repo,
            number,
            result.stage,
            now=now,
            fix_rounds=result.rounds,
            stuck_head=result.head if result.stage == "stuck" else None,
        )
    if (
        result.outcome in ("resumed", "launched")
        and not result.notice
        and event == "record_block"
        and isinstance(record, dict)
    ):
        delivered = reviewrecord.fixable_findings(record.get("findings"))
        if delivered:
            ask_history[key] = {"previous": list(delivered), "earlier": list(previous)}
    return result


def apply_sendback(store, result, *, now):
    """Write a `sendback_fix_round` outcome to the pipeline row. Pure writer.

    One upsert through `pipeline_set`: the stage and fix-round count
    come from the outcome, and a move to `stuck` records the head the
    limit fired at (`stuck_head`), so a later head change can release
    it again; leaving `stuck` clears the recorded head by passing
    nothing. One upsert either way: the outcome's ticket normally
    already carries a row (claiming sets `working`), and a bad stage
    or count raises `StoreError` from the one writer, like every
    other stage move.
    """
    store.pipeline_set(
        result.repo,
        result.number,
        result.stage,
        now=now,
        fix_rounds=result.rounds,
        stuck_head=result.head if result.stage == "stuck" else None,
    )
    return result.stage


def stuck_pipeline_sweep(
    store,
    pulls_by_key,
    *,
    pr_for,
    max_calls,
    now,
    out=None,
    err=None,
    events=None,
):
    """Release stuck pipeline rows whose head changed and CI is green.

    The pass's stuck half of the head-green rule, over reads the pass
    already makes: `pulls_by_key` is the pass's linked-pull map (a key
    missing there, or mapping to None, keeps the row stuck quietly:
    the listing already reported that outage), and `pr_for(repo,
    pr_number)` is the pass's single-PR read (the forge's, capped by
    `max_calls`, like the no-checks repair). A row with exactly one
    open linked pull reads that pull fresh: its head is the observed
    head and its checks state the CI read, and the release itself
    runs through the one step (a lazy import: the step lives with the
    other pipeline steps, which import this module). Any other shape
    keeps `stuck`: no pull, several open pulls, a merged or closed
    pull (left for its merge owner), an unreadable pull or checks
    state, or a red or pending read at any head. A `StoreError` on a
    corrupt row is reported and skipped, so one bad row never aborts
    the pass; a `ValueError` from an overlapping pass that already
    released the row is skipped quietly. Returns `{"released", "calls",
    "limited"}`: the
    released ticket keys, the PR reads spent, and whether the cap cut
    the sweep short.
    """
    from korapy import drivehub

    released = []
    calls = 0
    limited = False
    try:
        stuck = store.pipeline_stuck_rows()
    except board.StoreError as problem:
        if err is not None:
            print(f"korapy drive: stuck release skipped ({problem})", file=err)
        return {"released": released, "calls": calls, "limited": limited}
    for repo, number in stuck:
        ref = f"{repo}#{number}"
        pulls = (pulls_by_key or {}).get((repo, number))
        if not pulls:
            continue
        opened = eligibility.open_pulls(pulls)
        if len(opened) != 1:
            continue
        if max_calls is not None and calls >= max_calls:
            limited = True
            break
        try:
            pr = pr_for(repo, getattr(opened[0], "number", 0))
            calls += 1
        except Exception as problem:
            if err is not None:
                print(f"korapy drive: stuck {ref}: pull read failed ({problem})", file=err)
            continue
        head = getattr(pr, "head_sha", None)
        state = getattr(pr, "checks_state", None)
        if state not in ("passing", "pending", "failing"):
            if err is not None:
                print(f"korapy drive: stuck {ref}: checks unreadable, stage kept", file=err)
            continue
        try:
            stage = drivehub.pipeline_stuck_step(
                store,
                repo,
                number,
                now=now,
                observed_head=head,
                checks_state=state,
                out=out,
                err=err,
                events=events,
            )
        except board.StoreError as problem:
            if err is not None:
                print(f"korapy drive: stuck {ref}: row unreadable ({problem})", file=err)
            continue
        except ValueError:
            # An overlapping pass already released the row: the stage
            # move makes the second release raise, so skip quietly
            # instead of aborting the sweep on a won race.
            continue
        if stage != "stuck":
            released.append((repo, number))
    return {"released": released, "calls": calls, "limited": limited}


def run_no_checks_repair(
    *,
    rows_by_key,
    projects_for,
    live_units,
    forge,
    launcher,
    now,
    grace_s=DEFAULT_NO_CHECKS_GRACE_S,
    forge_max_calls=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    finished=None,
    skip_keys=(),
    out=None,
    err=None,
    events=None,
    idle=(),
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
):
    """Resume check-less stuck pull requests through the launch seam.

    `rows_by_key` maps `(repo, number)` to the pass's rows with linked
    pulls; `projects_for` maps each key to its owning project; `live_units`
    holds the `(repo, number)` pairs with a live unit; `forge` reads the
    pull request (merge state and head) plus the head check total; `launcher`
    is the existing launch path (`launcher(project, repo, number, "resume",
    holder, title, now=now, message=..., idle=idle)`). `worker_resumes`,
    `worker_resume_max`, `worker_resume_backoff_s`,
    `worker_resume_state_path` and `finished` are the pass's resume
    accounting, resolved exactly as the claim path resolves them: the
    same budget and backoff bound these resumes, a ticket inside the
    backoff window or past its budget is refused without launching,
    successes record through `record_worker_resume` and persist to the
    state path, and the updated map returns under `"worker_resumes"`.
    `skip_keys` holds `(repo, number)` pairs this pass already launched;
    they are skipped before any forge read, so a ticket the claim path
    resumed is never resumed twice. `forge_max_calls` (None spends
    uncapped; any non-int spends nothing) caps the forge reads for
    the pass: the launching pass
    threads what is left of its `drive.pulls_max_calls` budget, so the
    repair never spends outside the rendered pulls accounting.
    `refused_resumes`, `refused_backoff_max_s` and
    `refused_state_path` are the pass's refused-resume backoff,
    resolved exactly as the claim path resolves it: a refused repair
    launch records the reason and backs off with the same waits, a
    freed slot resets it, successes clear it, and the updated map
    returns under `"refused_resumes"`. Returns
    `{"resumed": [...], "refused": [...], "forge_calls": N,
    "forge_limited": bool, "worker_resumes": {...},
    "refused_resumes": {...}}`: `forge_limited`
    reads True when the cap stopped the repair with candidates left
    unread. Anything unreadable fails closed for that ticket; a refused
    launch (and a backoff or exhausted budget) is never recorded.
    `grace_s` of 0 disables the repair without spending any forge call.
    The loop pre-filters on the grace period alone (a read-saving
    shortcut for the age gate); every other gate lives in
    `no_checks_candidates`, and the resume bounds live in
    `worker_resume_plan`, so this function owns no second copy of
    either decision.
    """
    resumed: list = []
    refused: list = []
    calls = 0
    limited = False
    if forge_max_calls is None:
        cap = None
    elif isinstance(forge_max_calls, bool) or not isinstance(forge_max_calls, int):
        cap = 0
    else:
        cap = max(0, forge_max_calls)
    resume_max = worker_resume_max if worker_resume_max is not None else DEFAULT_WORKER_RESUME_MAX
    resume_backoff = (
        worker_resume_backoff_s
        if worker_resume_backoff_s is not None
        else DEFAULT_WORKER_RESUME_BACKOFF_S
    )
    if worker_resume_state_path is not None:
        resumes = prune_worker_resumes(load_worker_resumes(worker_resume_state_path), finished)
    else:
        resumes = dict(worker_resumes or {})
    refused_max = (
        refused_backoff_max_s
        if refused_backoff_max_s is not None
        else DEFAULT_REFUSED_BACKOFF_MAX_S
    )
    if refused_state_path is not None:
        slot_refused = load_refused_resumes(refused_state_path)
    else:
        slot_refused = dict(refused_resumes or {})
    if finished:
        _by_owner = dict(projects_for or {})
        _freed_owner_projects = {_by_owner[key] for key in finished if key in _by_owner}
        slot_refused = reset_refusals_on_free(slot_refused, _by_owner, _freed_owner_projects)
    live = set(live_units or ())
    skip = set(skip_keys or ())
    try:
        moment = float(now)
    except (TypeError, ValueError):
        return {
            "resumed": resumed,
            "refused": refused,
            "forge_calls": calls,
            "forge_limited": limited,
            "worker_resumes": resumes,
            "refused_resumes": slot_refused,
        }
    if isinstance(grace_s, bool) or not isinstance(grace_s, (int, float)) or grace_s <= 0:
        return {
            "resumed": resumed,
            "refused": refused,
            "forge_calls": calls,
            "forge_limited": limited,
            "worker_resumes": resumes,
            "refused_resumes": slot_refused,
        }
    if forge is None or launcher is None:
        return {
            "resumed": resumed,
            "refused": refused,
            "forge_calls": calls,
            "forge_limited": limited,
            "worker_resumes": resumes,
            "refused_resumes": slot_refused,
        }
    table = rows_by_key or {}
    owners = projects_for or {}
    rows = []
    pr_info: dict = {}
    for key in sorted(table):
        row = table[key]
        repo, number = key
        if not owners.get(key, ""):
            continue
        if getattr(row, "state", "") != "open":
            continue
        holder = getattr(row, "agent", "") or ""
        if not holder or not is_managed_agent(holder):
            continue
        if (repo, number) in skip:
            continue
        pulls = getattr(row, "pulls", ()) or ()
        opened = eligibility.open_pulls(pulls)
        if len(opened) != 1:
            continue
        pr_number = getattr(opened[0], "number", 0)
        try:
            updated = float(getattr(opened[0], "updated_at", 0.0))
        except (TypeError, ValueError):
            continue
        if moment - updated < grace_s:
            continue
        if cap is not None and calls >= cap:
            limited = True
            break
        try:
            pr = forge.pull_request(repo, pr_number)
            calls += 1
        except Exception as problem:
            if err is not None:
                print(
                    f"korapy drive: no-checks {repo}#{number}: pull read failed ({problem})",
                    file=err,
                )
            continue
        merge_state = getattr(pr, "merge_state", "")
        total = getattr(forge, "total_checks", None)
        if not callable(total):
            continue
        if cap is not None and calls >= cap:
            limited = True
            break
        try:
            check_count = total(repo, getattr(pr, "head_sha", ""))
            calls += 1
        except Exception as problem:
            if err is not None:
                print(
                    f"korapy drive: no-checks {repo}#{number}: checks read failed ({problem})",
                    file=err,
                )
            continue
        rows.append(row)
        pr_info[(repo, pr_number)] = (check_count, merge_state, updated)
    due = no_checks_candidates(rows, pr_info, live, moment, grace_s=grace_s)
    planned = []
    # Tickets waiting out a recorded backoff: no launch is attempted, so
    # there is nothing new to log. The refusal was already logged when it
    # was recorded; repeats stay quiet while the entry reports the wait.
    quiet_wait = set()
    for entry in due:
        due_repo, due_number, due_holder = entry[0], entry[1], entry[2]
        step = worker_resume_plan(
            resumes,
            due_repo,
            due_number,
            due_holder,
            now=moment,
            resume_max=resume_max,
            backoff_s=resume_backoff,
        )
        if step[0] == "resume":
            backoff = refused_plan(
                slot_refused, due_repo, due_number, now=moment, max_s=refused_max
            )
            if backoff[0] == "wait":
                _, wait_s, kind, why = backoff
                refused.append(
                    (
                        due_repo,
                        due_number,
                        _waiting_reason(f"{due_repo}#{due_number}", kind, wait_s, why),
                    )
                )
                quiet_wait.add((due_repo, due_number))
            else:
                planned.append(entry)
        elif step[0] == "wait":
            _, wait_s, attempt = step
            refused.append(
                (
                    due_repo,
                    due_number,
                    f"resume backoff, next try in {needsyou.format_span(wait_s)} "
                    f"(resume {attempt} of {resume_max})",
                )
            )
        else:
            _, spent = step
            refused.append(
                (
                    due_repo,
                    due_number,
                    f"resumes exhausted ({spent} of {resume_max}), held for the maintainer",
                )
            )

    def resume_one(due_repo, due_number, message):
        nonlocal resumes, slot_refused
        due_row = table[(due_repo, due_number)]
        due_holder = getattr(due_row, "agent", "") or ""
        title = getattr(due_row, "title", "") or f"{due_repo}#{due_number}"
        try:
            unit = launcher(
                owners[(due_repo, due_number)],
                due_repo,
                due_number,
                "resume",
                due_holder,
                title,
                now=moment,
                message=message,
                idle=idle,
            )
        except (launch.CapFull, launch.HeldError) as problem:
            slot_refused, kind, _logged = _note_refusal(
                slot_refused,
                due_repo,
                due_number,
                f"{problem}",
                now=moment,
                max_s=refused_max,
                path=refused_state_path,
                trouble=err,
            )
            entry = slot_refused.get((due_repo, due_number), {})
            wait_s = max(0.0, entry.get("next_at", moment) - moment)
            why = entry.get("reason", "")
            raise Exception(
                _waiting_reason(f"{due_repo}#{due_number}", kind, wait_s, why)
            ) from problem
        recorded = record_worker_resume(resumes, due_repo, due_number, due_holder, now=moment)
        if worker_resume_state_path is not None:
            try:
                save_worker_resumes(worker_resume_state_path, recorded)
            except OSError as problem:
                if err is not None:
                    print(
                        f"korapy drive: cannot save the worker resume state: {problem}",
                        file=err,
                    )
        resumes = recorded
        slot_refused = _clear_refused(
            slot_refused, due_repo, due_number, path=refused_state_path, trouble=err
        )
        return unit

    outcome = apply_no_checks_resumes(planned, resume_one=resume_one, events=events, now=moment)
    resumed.extend(outcome["resumed"])
    refused.extend(outcome["refused"])
    for repo, number in outcome["resumed"]:
        if out is not None:
            holder = getattr(table[(repo, number)], "agent", "")
            print(
                f"korapy drive: no-checks {repo}#{number}: resumed `{holder}` to merge the base",
                file=out,
            )
    for repo, number, problem in refused:
        if (repo, number) in quiet_wait:
            continue
        if err is not None:
            print(f"korapy drive: no-checks {repo}#{number}: resume refused ({problem})", file=err)
    return {
        "resumed": resumed,
        "refused": refused,
        "forge_calls": calls,
        "forge_limited": limited,
        "worker_resumes": resumes,
        "refused_resumes": slot_refused,
    }


def outside_pull_reason(pull, operators) -> str | None:
    """Why `pull` is outside work the loop never reviews, else None. Pure.

    The one check the gate's review routing and the clean review path
    share, over a linked pull or a forge pull request: a fork, or an
    author `operators` (the repo's maintainer logins) does not name.
    """
    author = str(getattr(pull, "author", "") or "")
    from_fork = getattr(pull, "from_fork", False)
    if not board.is_external(author, operators, from_fork):
        return None
    if from_fork:
        return f"pull #{pull.number} is from a fork, never reviewed"
    return f"pull #{pull.number} author `{author or 'unknown'}` is outside the maintainers"


def clean_pr_review_holdup(row, pr, *, operators, record) -> str | None:
    """Why a read pull request gets no reviewer, or None when due. Pure.

    The reason string behind `clean_pr_review_due`: the pass decides
    through that wrapper and calls this only for the skip line, and it
    is true exactly when this returns None, so the skip lines and the
    review decision never disagree. Each reason names the blocking fact
    (the holder, the fork, the outside author, the failing checks, the
    reviewed head) so the pass log shows the cause without reading the
    code. The caller pre-filters the pulls shape before spending a
    forge read; this rechecks it, so the two cannot disagree.
    """
    if row is None or pr is None:
        return "no linked pull read"
    if getattr(row, "state", "") != "open" or bool(getattr(row, "external", False)):
        return "ticket is not open"
    if iface.RESEARCH in (getattr(row, "labels", None) or ()):
        return "research tickets never take a reviewer"
    holder = getattr(row, "agent", "") or ""
    if holder:
        return f"worker `{holder}` still holds the claim, review waits for release"
    pulls = getattr(row, "pulls", ())
    if pulls is None:
        return "linked pulls unreadable"
    try:
        opened = eligibility.open_pulls(pulls)
    except TypeError:
        return "linked pulls unreadable"
    if len(opened) != 1:
        return "needs exactly one open linked pull"
    try:
        pr_number = int(getattr(pr, "number", 0))
        opened_number = int(getattr(opened[0], "number", 0))
    except (TypeError, ValueError):
        return "linked pull number unreadable"
    if pr_number != opened_number:
        return "linked pull number changed under the pass"
    if getattr(pr, "state", "") != forge.OPEN:
        return f"pull #{pr_number} is not open"
    outside = outside_pull_reason(pr, operators)
    if outside is not None:
        return outside
    checks = getattr(pr, "checks_state", "")
    if checks != "passing":
        return f"pull #{pr_number} checks are {checks or 'unknown'}, waiting for green"
    head = str(getattr(pr, "head_sha", "") or "").strip().lower()
    if not head:
        return f"pull #{pr_number} has no head commit"
    base = str(getattr(pr, "base_sha", "") or "").strip().lower()
    if not base or base == head:
        return f"pull #{pr_number} is empty, nothing to review"
    if isinstance(record, dict):
        commit = str(record.get("commit") or "").strip().lower()
        if commit and commit == head:
            return f"pull #{pr_number} already reviewed at {commit[:12]}, merge-ready"
    return None


def clean_pr_review_due(row, pr, *, operators, record) -> bool:
    """Whether an unclaimed clean pull request needs a reviewer. Pure.

    `row` is the pass's ticket row with linked pulls, `pr` the forge
    pull request for its open link, `operators` the maintainer logins
    for the repo, and `record` the ticket's latest proven review record
    (or None). True when the row is open and unclaimed, carries exactly
    one open linked pull matching `pr`, the forge pull is open at a
    passing head from a maintainer-owned branch with a commit on it,
    and no proven record names that head. A fork, an outside author, a
    missing or failing head, an empty diff, a research row, or a record
    already naming the head reads as not due, so the loop never reviews
    forks, outside work, red or empty heads, research tickets, or
    reviewed heads again.
    """
    return clean_pr_review_holdup(row, pr, operators=operators, record=record) is None


def _clean_hold_refusal(read_labels, row, *, label) -> str | None:
    """Why the clean review path must not review `row`, or None. Pure reads.

    With the `read_labels` seam this is the gate's hold check on the
    ticket and its linked pulls, through the same helper; without the
    seam only the ticket's own labels judge. A refusal names the ticket
    and the label, like the gate's skip.
    """
    repo = getattr(row, "repo", "")
    number = getattr(row, "number", 0)
    if read_labels is None:
        if hold.labels_held(getattr(row, "labels", None) or (), label):
            return f"{repo}#{number} carries {label}: held for the maintainer, no resume"
        return None
    linked = [(repo, pull.number) for pull in getattr(row, "pulls", None) or ()]
    return hold.reason(read_labels, (repo, number), linked, hold_label=label)


def review_attempts(final_rows, launched) -> set:
    """The (repo, number) pairs the clean review path leaves alone. Pure.

    Every ticket this pass launched, plus every review whose launch it
    already tried and lost or that waits out a refusal backoff: a
    second launch in the same pass would only bypass that backoff. A
    review the claim path refused before trying stays open to the
    clean path.
    """
    found = {(repo, number) for _, repo, number in launched}
    for row in final_rows:
        if row.kind == "review" and row.code in ("launch", WAITING_CODE):
            found.add((row.repo, row.number))
    return found


def _clean_quota_shut(owners, quota_for, ledger, moment) -> dict:
    """Projects whose quota gate is shut, mapped to the gate's roles text. Pure.

    `owners` maps ticket keys to project names; each project's quota
    input resolves exactly as the gate resolves it (the shared empty
    input when the project declares none), and the shut verdict comes
    from the same `quota.gate` helper with the same roles. An
    unreadable input fails closed, so a misconfigured project never
    launches past its quota.
    """
    shut = {}
    try:
        projects = sorted(set((owners or {}).values()))
    except TypeError:
        return shut
    for project in projects:
        if not project:
            continue
        try:
            source = (quota_for or {}).get(project, EMPTY_QUOTA)
            verdict = quota.gate(
                roles=sorted(source.chains),
                chains=source.chains,
                ledger=ledger,
                now=moment,
                stale_after=source.stale_after,
                low_pct=source.low_pct,
                unknown_blocks=source.unknown_blocks,
            )
        except Exception as problem:
            shut[project] = f"quota unreadable ({problem})"
            continue
        if verdict["shut"]:
            blocked = verdict["blocked"]
            roles = ", ".join(
                f"role {name!r} ({blocked[name]['state']})" for name in sorted(blocked)
            )
            shut[project] = roles
    return shut


def run_clean_pr_reviews(
    *,
    rows_by_key,
    projects_for,
    operators,
    forge,
    launcher,
    reviews,
    finished,
    store,
    host,
    now,
    out=None,
    err=None,
    events=None,
    idle=(),
    skip_keys=(),
    forge_max_calls=None,
    read_labels=None,
    hold_label=None,
    hold_labels=None,
    hold_disagreements=None,
    quota_for=None,
    ledger=None,
    held_worktrees=None,
):
    """Review clean pull requests the loop did not start. Never raises.

    `rows_by_key` maps `(repo, number)` to the pass's rows with linked
    pulls; `projects_for` maps each key to its owning project;
    `operators` maps tracker repos to maintainer logins (or carries the
    shared list, through the mirror helper); `forge` reads one pull
    request per ticket; `launcher` starts reviewers through the shared
    launch wrapper; `reviews` maps each key to its latest proven
    record; `finished` maps each key to its newest finished entry, but
    only reviewer-role entries skip this path: a finished reviewer
    owns the normal review (the review-missing suppression and the
    already-reviewed merge-ready verdict), while a finished worker or
    research entry on an unclaimed row is the rescue case this path
    exists for; the claim check, `skip_keys`, the record check, and
    the research guard in `clean_pr_review_due` carry the rest, so a
    released research row still never takes a reviewer. `store`
    claims each reviewed ticket and `host`/`now` stamp the claim.
    `skip_keys` holds pairs this pass already launched, so a ticket the
    claim path started is never reviewed twice. `forge_max_calls`
    caps the pull reads (None spends uncapped); past the cap the rest
    stays unchecked and `limited` reads True. `read_labels`,
    `hold_label`, `hold_labels` and `hold_disagreements` refuse held
    tickets exactly as the gate does: each ticket judges against its
    own project's label from the one `hold_labels_for` resolver, a
    project whose entries disagree is skipped loudly, and without the
    seam only the ticket's own labels judge; `quota_for` with `ledger`
    refuses projects whose quota gate is shut, so this path never
    launches past the refusals a normal review takeover meets. A
    `needs-decision` label refuses the same way unless the pull is
    otherwise due: a stuck ticket whose open pull is clean, green and
    unreviewed gets a reviewer anyway, since the review is the missing
    piece; any other skipped ticket logs the blocking reason, so the
    cause reads off the log without reading the code. `held_worktrees` maps
    `(repo, number)` to the live unit holding the worktree, resolved
    exactly as the gate resolves it; a held row is skipped like the
    gate skips it. Each due ticket claims a fresh reviewer id and
    launches a review with the pull author as its author through the
    shared wrapper, so an unreachable service manager reports
    `blocked` and a lost race keeps the fresh claim. Any other failed
    launch releases the fresh claim and skips the ticket. Returns
    `{"started", "forge_calls", "limited", "blocked"}`.
    """
    started: list = []
    calls = 0
    limited = False
    blocked = False
    table = rows_by_key or {}
    owners = projects_for or {}
    skip = set(skip_keys or ())
    done = {
        key
        for key, entry in (finished or {}).items()
        if _finished_role(entry) == reviewrecord.REVIEWER_ROLE
    }
    shared_label = hold_label if hold_label is not None else hold.HOLD_LABEL
    labels = hold_labels if isinstance(hold_labels, dict) else {}
    disagreed = hold_disagreements if isinstance(hold_disagreements, dict) else {}
    held = held_worktrees if isinstance(held_worktrees, dict) else {}
    if forge is None or launcher is None or store is None:
        return {"started": started, "forge_calls": calls, "limited": limited, "blocked": blocked}
    try:
        moment = float(now)
    except (TypeError, ValueError):
        return {"started": started, "forge_calls": calls, "limited": limited, "blocked": blocked}
    shut_projects = _clean_quota_shut(owners, quota_for, ledger, moment)
    if forge_max_calls is None:
        cap = None
    elif isinstance(forge_max_calls, bool) or not isinstance(forge_max_calls, int):
        cap = 0
    else:
        cap = max(0, forge_max_calls)
    for key in sorted(table):
        repo, number = key
        if key in skip or key in done:
            continue
        project = owners.get(key, "")
        if not project:
            continue
        row = table.get(key)
        if row is None or getattr(row, "state", "") != "open":
            continue
        if getattr(row, "external", False):
            continue
        if project in disagreed:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: project {project} "
                    "has conflicting board.hold_label entries, no review",
                    file=err,
                )
            continue
        project_label = labels.get(project, shared_label)
        refusal = _clean_hold_refusal(read_labels, row, label=project_label)
        if refusal is not None:
            if err is not None:
                print(f"korapy drive: clean review {repo}#{number}: {refusal}", file=err)
            continue
        holder = held.get(key)
        if holder is not None:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: claimed by a foreign "
                    f"launcher, unit `{holder}` holds the worktree, start refused",
                    file=err,
                )
            continue
        if project in shut_projects:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: "
                    f"quota refuses {shut_projects[project]}: skipped",
                    file=err,
                )
            continue
        pulls = getattr(row, "pulls", ())
        if pulls is None:
            if err is not None:
                cause = getattr(row, "pulls_error", "") or ""
                detail = f" ({cause})" if cause else ""
                print(
                    f"korapy drive: clean review {repo}#{number}: linked pulls unreadable{detail}",
                    file=err,
                )
            continue
        try:
            opened = eligibility.open_pulls(pulls)
        except TypeError:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: linked pulls unreadable",
                    file=err,
                )
            continue
        if len(opened) != 1:
            stuck = iface.NEEDS_DECISION in (getattr(row, "labels", None) or ())
            if (opened or stuck) and err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: "
                    f"{len(opened)} open linked pulls, need exactly one",
                    file=err,
                )
            continue
        try:
            pr_number = int(getattr(opened[0], "number", 0))
        except (TypeError, ValueError):
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: linked pull number unreadable",
                    file=err,
                )
            continue
        claimer = getattr(row, "agent", "") or ""
        if claimer:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: worker `{claimer}` "
                    "still holds the claim, review waits for release",
                    file=err,
                )
            continue
        if cap is not None and calls >= cap:
            limited = True
            break
        try:
            pr = forge.pull_request(repo, pr_number)
            calls += 1
        except Exception as problem:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: pull read failed ({problem})",
                    file=err,
                )
            continue
        ops = list(mirror._ops_for(operators, repo))
        record = (reviews or {}).get(key)
        if not clean_pr_review_due(row, pr, operators=ops, record=record):
            holdup = clean_pr_review_holdup(row, pr, operators=ops, record=record)
            if err is not None:
                line = f"korapy drive: clean review {repo}#{number}: {holdup}"
                if iface.NEEDS_DECISION in (getattr(row, "labels", None) or ()):
                    line += f"; carries {iface.NEEDS_DECISION}, waiting on the maintainer"
                print(line, file=err)
            continue
        if iface.NEEDS_DECISION in (getattr(row, "labels", None) or ()):
            if out is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: carries "
                    f"{iface.NEEDS_DECISION} but the pull is due for review, "
                    "reviewing anyway",
                    file=out,
                )
        try:
            agent = mint_agent(repo, number, host=host, now=moment)
            claimed = store.claim(repo, number, agent, host, now=moment)
        except Exception as problem:
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: claim refused ({problem})",
                    file=err,
                )
            continue
        title = getattr(row, "title", "") or f"{repo}#{number}"
        exc_box: list = []
        unit, note, _code, unreachable, race = _start_unit(
            launcher,
            project=project,
            repo=repo,
            number=number,
            kind="review",
            agent=claimed.agent,
            title=title,
            now=moment,
            author=str(getattr(pr, "author", "") or ""),
            idle=idle,
            exc_box=exc_box,
        )
        blocked = blocked or unreachable
        if unit is None:
            if not race:
                try:
                    store.release(repo, number, claimed.agent, claimed.epoch, now=moment)
                except Exception:
                    pass
            if err is not None:
                print(
                    f"korapy drive: clean review {repo}#{number}: review refused ({note})",
                    file=err,
                )
            continue
        started.append(key)
        if events is not None:
            events.append(
                {
                    "event": "start",
                    "at": moment,
                    "project": project,
                    "ticket": f"{repo}#{number}",
                    "kind": "review",
                    "reason": f"{repo}#{number}: clean pull #{pr_number} needs a review",
                }
            )
        if out is not None:
            print(
                f"korapy drive: clean review {repo}#{number}: reviewer started for pull #{pr_number}",
                file=out,
            )
    return {"started": started, "forge_calls": calls, "limited": limited, "blocked": blocked}


#: The resume refusals no later pass can clear by retrying.
RESUME_UNCLAIMED = "unclaimed"
RESUME_EXHAUSTED = "exhausted"
RESUME_UNDRIVEN = "undriven"
PERMANENT_RESUME_REFUSALS = frozenset({RESUME_UNCLAIMED, RESUME_EXHAUSTED, RESUME_UNDRIVEN})


class ResumeRefused(RuntimeError):
    """A resume refused before launching, with a structured reason `code`."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _run_answer_settlement(
    items,
    *,
    driven,
    live_units,
    comments_for,
    tracker_factory,
    launcher,
    now,
    finished=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    answered_max_age_s=None,
    labels_tracker_factory=None,
    out=None,
    err=None,
    events=None,
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
):
    """Settle maintainer answers within the pass: close or resume. Thin seam.

    Only open tickets without `needs-decision` and with no live unit
    are read: those are the answered tickets no worker watches
    anymore. Their comments are read once each through `comments_for`
    (unreadable ones settle nothing), the due ones are detected
    through `answer_followups`, closes go through their tracker, and
    resumes go through `launcher` as `"resume"` rounds on the same
    holder, bounded by the worker resume budget and backoff like the
    no-checks repair. A close needs no holder (the worker may already
    be gone), while a resume still needs its managed holder, so an
    unclaimed or foreign-held resume refuses instead of launching. A
    refused close older than `answered_max_age_s` (None settles without
    ever relabeling) gets `needs-decision` back, so the next pass lists
    it as a decision again, as does a stale resume refusal that can never
    converge by retrying (an unclaimed holder, an exhausted budget, or
    no driving project); backoff waits and other launcher errors keep
    retrying. A resume the launch path refuses for a slot (`CapFull`)
    or a hold (`HeldError`) joins the same refused-resume backoff as
    the claiming pass and the no-checks repair: the full reason logs
    once per kind, retries wait longer after each refusal up to
    `refused_backoff_max_s`, a freed slot or a new kind resets the
    wait, and a resume that starts clears the ticket's streak. Board
    repos read comments and restore the label through
    `labels_tracker_factory`
    (None leaves board tickets unreadable, exactly as before), while
    the close itself still goes through their own tracker and keeps
    refusing.
    Returns `{"closed", "resumed", "refused", "worker_resumes",
    "refused_resumes"}`.
    """
    live = set(live_units or ())
    candidates = []
    for item in items or ():
        if getattr(item, "state", "open") != "open":
            continue
        labels = tuple(getattr(item, "labels", None) or ())
        if iface.NEEDS_DECISION in labels:
            continue
        if (item.repo, item.number) in live:
            continue
        candidates.append(item)
    keys = {(item.repo, item.number) for item in candidates}
    if not keys:
        return {
            "closed": [],
            "resumed": [],
            "refused": [],
            "worker_resumes": dict(worker_resumes or {}),
            "refused_resumes": dict(refused_resumes or {}),
        }
    comment_errors: dict = {}
    answer_comments_for = comments_for
    if labels_tracker_factory is not None:
        answer_comments_for = _comments_with_labels_fallback(comments_for, labels_tracker_factory)
    try:
        comments_by_key = research_comments_map(keys, answer_comments_for, errors=comment_errors)
    except iface.TrackerRateLimited:
        raise
    for key in sorted(comment_errors):
        if out is not None:
            print(
                f"{key[0]}#{key[1]}: answer comments unreadable,"
                f" followup deferred ({comment_errors[key]})",
                file=out,
            )
    due = answer_followups(candidates, comments_by_key)
    if not due:
        return {
            "closed": [],
            "resumed": [],
            "refused": [],
            "worker_resumes": dict(worker_resumes or {}),
            "refused_resumes": dict(refused_resumes or {}),
        }
    resume_max = worker_resume_max if worker_resume_max is not None else DEFAULT_WORKER_RESUME_MAX
    resume_backoff = (
        worker_resume_backoff_s
        if worker_resume_backoff_s is not None
        else DEFAULT_WORKER_RESUME_BACKOFF_S
    )
    if worker_resume_state_path is not None:
        resumes = prune_worker_resumes(load_worker_resumes(worker_resume_state_path), finished)
    else:
        resumes = dict(worker_resumes or {})
    refused_max = (
        refused_backoff_max_s
        if refused_backoff_max_s is not None
        else DEFAULT_REFUSED_BACKOFF_MAX_S
    )
    if refused_state_path is not None:
        slot_refused = load_refused_resumes(refused_state_path)
    else:
        slot_refused = dict(refused_resumes or {})
    by_repo = {repo: project for project, repos in (driven or {}).items() for repo in (repos or ())}
    freed = {by_repo[repo] for (repo, _number) in (finished or {}) if repo in by_repo}
    if freed:
        slot_refused = reset_refusals_on_free(
            slot_refused,
            {key: by_repo.get(key[0]) for key in slot_refused},
            freed,
        )
        if refused_state_path is not None:
            try:
                save_refused_resumes(refused_state_path, slot_refused)
            except OSError as problem:
                if err is not None:
                    print(
                        f"korapy drive: cannot save the refused-resume state: {problem}",
                        file=err,
                    )
    try:
        moment = float(now)
    except (TypeError, ValueError):
        moment = 0.0
    table = {(item.repo, item.number): item for item in candidates}
    owners = {}
    for item in candidates:
        try:
            owners[(item.repo, item.number)] = driving_project(driven, item.repo)
        except Exception:
            continue
    closed = []
    resumed = []
    refused = []

    def resume_one(repo, number, message):
        nonlocal slot_refused
        key = (repo, number)
        row = table.get(key)
        if row is None:
            raise RuntimeError(f"{repo}#{number}: no pass row, resume refused")
        holder = getattr(row, "agent", "") or ""
        if not holder or not is_managed_agent(holder):
            raise ResumeRefused(RESUME_UNCLAIMED, f"{repo}#{number}: unclaimed, resume refused")
        step = worker_resume_plan(
            resumes,
            repo,
            number,
            holder,
            now=moment,
            resume_max=resume_max,
            backoff_s=resume_backoff,
        )
        if step[0] == "wait":
            _, wait_s, attempt = step
            raise RuntimeError(
                f"resume backoff, next try in {needsyou.format_span(wait_s)} "
                f"(resume {attempt} of {resume_max})"
            )
        if step[0] == "exhausted":
            raise ResumeRefused(RESUME_EXHAUSTED, "resumes exhausted, held for the maintainer")
        project = owners.get(key)
        if not project:
            raise ResumeRefused(
                RESUME_UNDRIVEN, f"{repo}#{number}: no driving project, resume refused"
            )
        wait = refused_plan(slot_refused, repo, number, now=moment, max_s=refused_max)
        if wait[0] == "wait":
            _, wait_s, kind, why = wait
            raise RuntimeError(_waiting_reason(f"{repo}#{number}", kind, wait_s, why))
        title = getattr(row, "title", "") or f"{repo}#{number}"
        try:
            unit = launcher(
                project,
                repo,
                number,
                "resume",
                holder,
                title,
                now=moment,
                message=message,
                idle=(),
            )
        except (launch.CapFull, launch.HeldError) as problem:
            slot_refused, kind, _logged = _note_refusal(
                slot_refused,
                repo,
                number,
                f"{problem}",
                now=moment,
                max_s=refused_max,
                path=refused_state_path,
                trouble=err,
            )
            entry = slot_refused.get((repo, number), {})
            wait_s = max(0.0, entry.get("next_at", moment) - moment)
            why = entry.get("reason", "")
            raise RuntimeError(_waiting_reason(f"{repo}#{number}", kind, wait_s, why)) from problem
        recorded = record_worker_resume(resumes, repo, number, holder, now=moment)
        if worker_resume_state_path is not None:
            try:
                save_worker_resumes(worker_resume_state_path, recorded)
            except OSError as problem:
                if err is not None:
                    print(
                        f"korapy drive: cannot save the worker resume state: {problem}",
                        file=err,
                    )
        resumes.update(recorded)
        slot_refused = _clear_refused(
            slot_refused, repo, number, path=refused_state_path, trouble=err
        )
        return unit

    outcome = settle_answers(
        due,
        tracker_factory=tracker_factory,
        resume_one=resume_one,
        events=events,
        now=moment,
        out=out,
        err=err,
    )
    closed.extend(outcome["closed"])
    resumed.extend(outcome["resumed"])
    refused.extend(outcome["refused"])
    if answered_max_age_s is not None:
        _relabel_stale_answer_refusals(
            due,
            refused,
            table,
            comments_by_key,
            refusal_codes=outcome["refusal_codes"],
            tracker_factory=tracker_factory,
            labels_tracker_factory=labels_tracker_factory,
            now=moment,
            max_age_s=answered_max_age_s,
            out=out,
            events=events,
        )
    return {
        "closed": closed,
        "resumed": resumed,
        "refused": refused,
        "worker_resumes": resumes,
        "refused_resumes": slot_refused,
    }


def _relabel_stale_answer_refusals(
    due,
    refused,
    table,
    comments_by_key,
    *,
    refusal_codes,
    tracker_factory,
    labels_tracker_factory=None,
    now,
    max_age_s,
    out=None,
    events=None,
):
    """Restore `needs-decision` on stale refused answers. Thin seam.

    `due` and `refused` are the settlement's own lists, `table` maps keys
    to pass rows and `comments_by_key` the comments just read. A refused
    `"close"` older than `max_age_s` can never converge by retrying, and
    neither can a refused `"resume"` whose code in `refusal_codes` is in
    `PERMANENT_RESUME_REFUSALS` (an unclaimed holder, an exhausted
    budget, or no driving project; the refusal text is never read), so
    the loop hands those tickets back: the label goes on first, then the
    journal entry, so the next pass lists them as decisions through the
    offline label path. Backoff waits and other launcher errors keep
    retrying instead (a holder may reappear, and the resume budget
    escalates on its own path). A ticket the tracker cannot label defers
    to a later pass. Returns the relabeled keys in sorted order.
    """
    from korapy import answer as answer_mod

    refused_keys = {(repo, number) for repo, number, _ in refused or ()}
    action_by_key = {(repo, number): action for repo, number, action in due or ()}
    close_keys = {key for key, action in action_by_key.items() if action == "close"}
    resume_keys = {
        key
        for key, action in action_by_key.items()
        if action == "resume" and refusal_codes.get(key) in PERMANENT_RESUME_REFUSALS
    }
    targets = sorted((close_keys | resume_keys) & refused_keys)
    rows = [table[key] for key in targets if key in (table or {})]
    stale = answer_mod.stale_answered(
        rows,
        {key: (comments_by_key or {}).get(key) for key in targets},
        now=now,
        max_age_s=max_age_s,
    )
    relabeled = []
    for repo, number in stale:
        ref = f"{repo}#{number}"
        action = action_by_key.get((repo, number), "close")
        tracker = None
        if tracker_factory is not None:
            try:
                tracker = tracker_factory(repo)
            except KeyError:
                tracker = None
        if tracker is None:
            if out is not None:
                print(f"{ref}: stale {action} refused, relabel deferred (no tracker)", file=out)
            continue
        add_label = getattr(tracker, "add_label", None)
        if add_label is None and labels_tracker_factory is not None:
            try:
                labels_tracker = labels_tracker_factory(repo)
            except KeyError:
                labels_tracker = None
            add_label = getattr(labels_tracker, "add_label", None)
        if add_label is None:
            if out is not None:
                print(f"{ref}: stale {action} refused, relabel deferred (no label seam)", file=out)
            continue
        try:
            add_label(repo, number, iface.NEEDS_DECISION)
        except iface.TrackerRateLimited:
            raise
        except iface.TrackerError as problem:
            if out is not None:
                print(f"{ref}: stale {action} refused, relabel deferred ({problem})", file=out)
            continue
        relabeled.append((repo, number))
        if out is not None:
            print(
                f"{ref}: {action} keeps failing, needs-decision restored so it lists again",
                file=out,
            )
        if events is not None:
            try:
                events.append({"event": "answer-stale", "at": now, "ticket": ref})
            except Exception:
                pass
    return sorted(relabeled)


settings.register(
    "eligibility.milestone_first",
    bool,
    False,
    "order one project's start requests by milestone first (earliest "
    "due date, then version title, unmilestoned and closed-milestone "
    "last) instead of by priority alone",
)

#: The agent id prefix the loop mints. Claim routing trusts only this
#: prefix to tell a managed holder (an id this loop minted) from a
#: foreign one (an operator or another host, adopted through resync).
#: The only parser for it; the minter lands with the claims pass,
#: reusing this prefix.
MANAGED_PREFIX = "drive-"


def is_managed_agent(agent) -> bool:
    """Whether `agent` is an id this loop minted. Pure."""
    return isinstance(agent, str) and agent.startswith(MANAGED_PREFIX)


def agent_host_segment(configured="", *, hostname="") -> str:
    """The host segment for minted agent ids. Pure.

    A configured display name is used with `/` replaced by `-`; an
    empty or blank one falls back to a short stable hash of the
    hostname, never the hostname itself: claim agent values are
    mirrored to the tracker, so a raw hostname there would publish the
    deployment. Either way the segment is opaque and slash-free.
    """
    text = str(configured).strip() if configured else ""
    if text:
        return text.replace("/", "-")
    return hashlib.sha256(str(hostname or "").encode("utf-8")).hexdigest()[:8]


def mint_agent(repo, number, *, host, now) -> str:
    """One fresh agent id for (`repo`, `number`). Pure.

    Opaque to every reader except debugging: only `is_managed_agent`
    parses it, and only for the prefix. The id is `drive-<hash8>-<n>`
    where the hash covers the host segment, the repo and the epoch
    seconds and `n` is the ticket number, so it carries no path or
    name and stays short enough for a tracker label: `agent:<id>` fits
    32 characters for ticket numbers up to 11 digits. `Claim.epoch`
    stays the fencing token, never this id. `host` is the display
    segment from
    `agent_host_segment`, never the raw hostname: the claim is mirrored
    to the tracker, so a raw hostname here would publish the
    deployment.
    """
    digest = hashlib.sha256(f"{host}\0{repo}\0{int(now)}".encode("utf-8")).hexdigest()[:8]
    return f"{MANAGED_PREFIX}{digest}-{int(number)}"


def route_kind(kind, holder) -> str:
    """The effective kind for `kind` against the row's holder. Pure.

    A resume or fix naming an unclaimed ticket means its holder went
    away between eligibility and gating; the request is reclassified as
    a fresh start on the same ticket. Everything else passes through.
    """
    if not holder and kind in ("resume", "fix"):
        return "start"
    return kind


@dataclass(frozen=True)
class QuotaSource:
    """One project's quota input for the gate: its model chains plus the
    thresholds the gate judges the shared ledger by. Plain data; the pass
    resolves each project's entry from its own settings and the account
    pool, through the shared freshness helper.
    """

    chains: dict = field(default_factory=dict)
    stale_after: float = accounts.DEFAULT_STALE_AFTER_S
    low_pct: float = quota.DEFAULT_LOW_PCT
    unknown_blocks: bool = quota.DEFAULT_UNKNOWN_BLOCKS


#: The quota input for rows without a project (withdrawn rows and safety
#: fallbacks): no chains, so the quota gate always passes them.
EMPTY_QUOTA = QuotaSource()


@dataclass(frozen=True)
class Gated:
    """One candidate after the gate order: proceed or skip, with the words.

    `kind` is the effective kind after reclassification; `verdict` is that
    kind when the candidate proceeds and `"skip"` otherwise; `code` names
    the failing gate (`"row"`, `"blocked"`, `"claim"`, `"review-missing"`,
    `"area"`, `"hold"`, an admission code, or `QUOTA_CODE`, with later
    passes adding codes such as `"launch"` and `DAY_CAP_CODE`) and is `""`
    when the candidate proceeds.
    """

    project: str
    repo: str
    number: int
    kind: str
    verdict: str
    reason: str
    code: str


def _skip(candidate, kind, code, reason) -> Gated:
    """The skip verdict for a candidate that names its repo and number."""
    if candidate.request is not None:
        repo, number = candidate.request.repo, candidate.request.number
    elif candidate.row is not None:
        repo, number = candidate.row.repo, candidate.row.number
    else:
        repo, number = "?", 0
    return Gated(
        project=candidate.project,
        repo=repo,
        number=number,
        kind=kind,
        verdict="skip",
        reason=reason,
        code=code,
    )


def _named_pulls(pulls) -> str:
    """Every pull request in `pulls` by number, for a refusal reason. Pure.

    One reads `pull #9` and more read `pulls #9, #4`, in listing order:
    a ticket can carry several open pulls, and a reason that names only
    the first hides the rest.
    """
    numbers = ", ".join(f"#{pull.number}" for pull in pulls)
    return f"pull {numbers}" if len(pulls) == 1 else f"pulls {numbers}"


def _merge_ready_record(reviews, key, fix_threshold):
    """The ticket's latest review record when it is merge-ready, else None. Pure.

    Merge-ready means an approving verdict with no finding that still
    wants a fix round at `fix_threshold` (falsy reads the shared
    default, following it past import time).
    """
    record = (reviews or {}).get(key)
    if not reviewrecord.approves(record):
        return None
    if reviewrecord.fix_wanted(record, fix_threshold or reviewrecord.DEFAULT_FIX_THRESHOLD):
        return None
    return record


def released_worker(newest) -> str | None:
    """The finished worker behind an unclaimed row, else None. Pure.

    `newest` is the ticket's newest finished entry. Only a recorded
    worker role hands to a reviewer once its claim is gone: with no
    claim left to match, an entry with another or no role proves no
    finished work. A failed worker never does, exactly as while it
    held the claim, and an entry without an id names no author.
    """
    if _finished_role(newest) != prompts.WORKER_ROLE:
        return None
    if worker_failed_outcome(_finished_outcome(newest)):
        return None
    return _finished_agent(newest) or None


def _stale_area_holder(holder, *, claims_by_key=None, live_keys=None) -> bool:
    """Whether a managed agent label with no live backing never holds. Pure.

    A ticket with no worker, no open pull request and no claim never
    counts against an area limit: a stale `drive-*` label whose store
    claim is gone and whose unit is gone holds nothing, so an answered
    no-code ticket stops refusing the next ticket once nobody is on
    it. Foreign labels still hold (their work lives outside the
    registry), and unreadable pulls still hold (failing closed). Both
    `claims_by_key` and `live_keys` must be given to judge staleness;
    with neither, every label holds as before, so plans and tests
    without live state keep the old wording.
    """
    agent = getattr(holder, "agent", "") or ""
    if not agent or not is_managed_agent(agent):
        return False
    if claims_by_key is None or live_keys is None:
        return False
    pulls = getattr(holder, "pulls", ())
    if pulls is None:
        return False
    try:
        opened = eligibility.open_pulls(pulls)
    except TypeError:
        return False
    if opened:
        return False
    key = (holder.repo, holder.number)
    if key in live_keys:
        return False
    try:
        claimed = key in claims_by_key
    except TypeError:
        return False
    return not claimed


def area_refusal(
    candidate,
    holders,
    *,
    prefix,
    hold_until_merged=True,
    fail_open=False,
    area_cap=1,
    area_caps=None,
    claims_by_key=None,
    live_keys=None,
):
    """The area skip reason for a start candidate, else None. Pure.

    `candidate` is the candidate's row and `holders` every row in the
    same project's driven set, both already read: no tracker, forge,
    clock or settings access inside. A live claim (managed or foreign)
    holds, as does an open linked pull while `hold_until_merged`;
    unreadable pulls (None) hold too, failing closed, unless
    `fail_open` reads claim-held areas only. Whether a closed holder
    holds is `eligibility.area_hold`'s call alone (it never holds:
    closing frees the slot at once), and a stale managed label
    with no worker, no open pull and no claim never holds either (see
    `_stale_area_holder`). The candidate's own row never blocks
    itself. An empty prefix disables the lock. `area_cap` is the
    workers allowed at once in one area and `area_caps` maps full area
    labels to per-area overrides; the longest override that equals or
    prefixes the candidate's area wins. The reason names the ticket
    and the area: with a limit of one it names the holding ticket
    exactly as the single lane did, and past one it names the limit
    and its holders, so the `--plan` table and the journal read the
    same words. `claims_by_key` and `live_keys` carry the pass's live
    backing for the staleness check; with neither, every label holds
    as before.
    """
    if not prefix:
        return None
    if area_cap == 1 and not area_caps:
        for holder in holders or ():
            if holder.repo == candidate.repo and holder.number == candidate.number:
                continue
            if _stale_area_holder(holder, claims_by_key=claims_by_key, live_keys=live_keys):
                continue
            seen = holder
            if fail_open and getattr(holder, "pulls", ()) is None:
                seen = replace(holder, pulls=())
            area = eligibility.area_hold(
                candidate, [seen], prefix=prefix, hold_until_merged=hold_until_merged
            )
            if area is None:
                continue
            ref = f"{candidate.repo}#{candidate.number}"
            other = f"{holder.repo}#{holder.number}"
            if getattr(holder, "agent", ""):
                return (
                    f"{ref}: area `{area}` held by {other} (agent `{holder.agent}`), start refused"
                )
            if getattr(holder, "pulls", ()) is None:
                return (
                    f"{ref}: area {area} possibly held by {other} (pulls unreadable), start refused"
                )
            opened = eligibility.open_pulls(holder.pulls)
            if opened:
                return f"{ref}: area `{area}` held by {other} {_named_pulls(opened)}, start refused"
            return f"{ref}: area `{area}` held by {other}, start refused"
        return None
    candidate_areas = eligibility.area_paths(candidate.labels, prefix=prefix)
    if not candidate_areas:
        return None
    ref = f"{candidate.repo}#{candidate.number}"
    for candidate_area in candidate_areas:
        limit = eligibility.area_limit(candidate_area, cap=area_cap, caps=area_caps, prefix=prefix)
        label = prefix + ":".join(candidate_area)
        probe = replace(candidate, labels=(label,))
        overlapping = []
        for holder in holders or ():
            if holder.repo == candidate.repo and holder.number == candidate.number:
                continue
            if _stale_area_holder(holder, claims_by_key=claims_by_key, live_keys=live_keys):
                continue
            seen = holder
            if fail_open and getattr(holder, "pulls", ()) is None:
                seen = replace(holder, pulls=())
            if (
                eligibility.area_hold(
                    probe, [seen], prefix=prefix, hold_until_merged=hold_until_merged
                )
                is None
            ):
                continue
            overlapping.append(holder)
        if len(overlapping) < limit:
            continue
        if limit == 1:
            other = f"{overlapping[0].repo}#{overlapping[0].number}"
            first = overlapping[0]
            if getattr(first, "agent", ""):
                return f"{ref}: area `{':'.join(candidate_area)}` held by {other} (agent `{first.agent}`), start refused"
            if getattr(first, "pulls", ()) is None:
                return f"{ref}: area {':'.join(candidate_area)} possibly held by {other} (pulls unreadable), start refused"
            opened = eligibility.open_pulls(first.pulls)
            if opened:
                return f"{ref}: area `{':'.join(candidate_area)}` held by {other} {_named_pulls(opened)}, start refused"
            return f"{ref}: area `{':'.join(candidate_area)}` held by {other}, start refused"
        held = ", ".join(f"{holder.repo}#{holder.number}" for holder in overlapping)
        return (
            f"{ref}: area `{':'.join(candidate_area)}` at limit {limit} "
            f"(held by {held}), start refused"
        )
    return None


def drain_refusal(candidate_row, waiters, *, prefix) -> str | None:
    """The priority-drain skip reason for a start candidate, else None. Pure.

    `waiters` are `(areas, priority, ref)` triples for the tickets
    already refused on their area limit this pass. While a waiter with
    a strictly higher priority rank waits in an overlapping area, no
    lower-priority ticket starts there. The reason names the ticket,
    the area and the waiting ticket, so the `--plan` table, `why` and
    the journal read the same words.
    """
    if not prefix or not waiters:
        return None
    areas = eligibility.area_paths(candidate_row.labels, prefix=prefix)
    if not areas:
        return None
    priority = getattr(candidate_row, "priority", "")
    if not isinstance(priority, str):
        priority = ""
    hit = eligibility.drain_block(areas, priority, waiters)
    if hit is None:
        return None
    area, waiter_ref, waiter_priority = hit
    ref = f"{candidate_row.repo}#{candidate_row.number}"
    return f"{ref}: area `{area}` drains to {waiter_ref} (priority `{waiter_priority}` waiting), start refused"


def contended_areas(
    candidate_row,
    holders,
    *,
    prefix,
    hold_until_merged=True,
    fail_open=False,
    area_cap=1,
    area_caps=None,
    claims_by_key=None,
    live_keys=None,
):
    """The candidate's areas already at their worker limit. Pure.

    Each of the candidate's areas is probed alone through
    `area_refusal`, so a waiter claims exactly the areas the gate
    refuses it on: a limit-refused ticket in a roomy second area
    never drains that area. Returns the paths at their limit, in the
    candidate's label order.
    """
    areas = eligibility.area_paths(candidate_row.labels, prefix=prefix)
    if not prefix or not areas:
        return []
    found = []
    for area in areas:
        probe = replace(candidate_row, labels=(prefix + ":".join(area),))
        if (
            area_refusal(
                probe,
                holders,
                prefix=prefix,
                hold_until_merged=hold_until_merged,
                fail_open=fail_open,
                area_cap=area_cap,
                area_caps=area_caps,
                claims_by_key=claims_by_key,
                live_keys=live_keys,
            )
            is not None
        ):
            found.append(area)
    return found


def area_waiters(
    project,
    gated,
    rows_by_key,
    holders,
    *,
    prefix,
    hold_until_merged=True,
    fail_open=False,
    area_cap=1,
    area_caps=None,
    claims_by_key=None,
    live_keys=None,
):
    """The priority-drain waiters for one project: `[(areas, priority, ref)]`. Pure.

    Waiters are the project's starts refused on their area limit this
    pass: each names its contended areas (only the areas at their
    limit, never a roomy second area), its priority rank and its ref.
    Every entry re-fails the limit check against the pass holders, so
    only genuine limit refusals wait, never a ticket the drain already
    renamed or one refused for another cause under the same code.
    Later lower-priority starts in overlapping areas drain behind them.
    """
    if not prefix:
        return []
    found = []
    for entry in gated or ():
        if entry.project != project or entry.kind != "start" or entry.code != "area":
            continue
        row = (rows_by_key or {}).get((entry.repo, entry.number))
        if row is None:
            continue
        areas = contended_areas(
            row,
            holders,
            prefix=prefix,
            hold_until_merged=hold_until_merged,
            fail_open=fail_open,
            area_cap=area_cap,
            area_caps=area_caps,
            claims_by_key=claims_by_key,
            live_keys=live_keys,
        )
        if not areas:
            continue
        priority = getattr(row, "priority", "")
        if not isinstance(priority, str):
            priority = ""
        found.append((areas, priority, f"{row.repo}#{row.number}"))
    return found


def blocked_refusal(row, states=None) -> str | None:
    """The blocked-by skip reason for a candidate's row, else None. Pure.

    `row` is the candidate's row and `states` maps `(repo, number)` to
    the stored ticket state; a missing map reads every ref as
    unresolvable, failing closed. A same-repo ref blocks while its
    ticket is anything but closed (an unknown ticket reads as not
    found, also blocking, so a dependency the sync never stored never
    starts); a ref to another repository blocks whatever that ticket
    says, named in full; an unparseable entry blocks naming its text.
    The reason names the ticket and the blocker, so the `--plan`
    table, the journal and the dashboard read the same words.
    """
    extra = row.extra if isinstance(row.extra, dict) else {}
    refs = extra.get("blocked_by")
    if not refs:
        return None
    ref = f"{row.repo}#{row.number}"
    if isinstance(refs, str):
        return f"{ref}: blocked by {refs}, start refused"
    if not isinstance(refs, (list, tuple)):
        return f"{ref}: blocked by {refs!r}, start refused"
    for entry in refs:
        if not isinstance(entry, str):
            return f"{ref}: blocked by {entry!r}, start refused"
        name, sep, number = entry.rpartition("#")
        if not sep or not name or not number.isdigit():
            return f"{ref}: blocked by {entry}, start refused"
        if name != row.repo:
            return f"{ref}: blocked by {entry} (another repository), start refused"
        state = (states or {}).get((name, int(number)))
        if state == "closed":
            continue
        detail = state if isinstance(state, str) and state else "not found"
        return f"{ref}: blocked by #{number} ({detail}), start refused"
    return None


def _branch_green_repos(items, union) -> list:
    """Sorted repos in ``union`` with at least one row in ``items``. Pure.

    The default-branch gate only needs the repositories the pass
    actually holds rows for; a driven repository with no rows costs
    no check-status read. Callers pass the pass's store rows and its
    driven union; rows outside the union never reach the gate.
    """
    union_set = set(union or ())
    repos = {item.repo for item in items or () if item.repo in union_set}
    return sorted(repos)


#: The default-branch gate verdict for a repository with no signal.
#: Neither green nor red: the status carried no posted statuses and no
#: check runs exist on the head, so the gate stays open while reporting
#: it. Distinct from None (unreadable), which fails closed.
BRANCH_UNKNOWN = "unknown"

#: The default-branch gate verdict while checks are still running.
#: Like BRANCH_UNKNOWN (no signal at all) it never pauses the gate:
#: the head shows work in flight but no completed failure. The pass
#: reports it as still running (not as no signal) so a busy branch
#: is visibly being watched. The one reading the forge interface
#: returns (``forge.RUNNING``); this is the gate map's spelling.
BRANCH_RUNNING = forge.RUNNING

#: The journaled word per default-branch gate verdict: the one
#: vocabulary the pass journals, `drivestate.drive_status` surfaces
#: as the drive section's `branch_readings`, and the TUI status bar
#: renders. An unexpected verdict journals as unreadable, so the
#: status bar fails closed instead of guessing.
BRANCH_READING_WORDS = {
    True: "green",
    False: "red",
    None: "unreadable",
    BRANCH_UNKNOWN: "unknown",
    BRANCH_RUNNING: "running",
}


def branch_readings(branch_green) -> dict:
    """The journaled per-repo default-branch readings. Pure.

    `{repo: word}` with the `BRANCH_READING_WORDS` word per gate
    verdict, sorted by repo; None (gate disabled) or an empty map
    reads as no readings. The pass journals this map beside the
    unknown/running lists, and `drivestate.drive_status` surfaces the
    last event for the snapshot's drive section.
    """
    if not branch_green:
        return {}
    return {
        repo: BRANCH_READING_WORDS.get(reading, "unreadable")
        for repo, reading in sorted(branch_green.items())
    }


def branch_green_map(repos, gate_forge, cache=None) -> tuple:
    """``({repo: True | False | None | BRANCH_UNKNOWN | BRANCH_RUNNING}, calls)``.

    One ``default_branch_green`` read per repository; hits in ``cache``
    (a ``{repo: True | False | None | BRANCH_UNKNOWN | BRANCH_RUNNING}``
    the pass threads through) cost no call. True reads as green,
    False as red, None as unreadable (the forge raised), BRANCH_UNKNOWN
    as no signal at all (the forge returned None), BRANCH_RUNNING as
    checks still in flight with no completed failure (the forge
    returned ``forge.RUNNING``): callers fail closed for fresh starts
    and merges on red and unreadable, and open for resumes, for
    unknown and for running. Never raises. ``calls`` counts the gate
    reads this call spent (one per repository), so the pass summary
    can show them; each read fans out to one repo-object read for
    the default-branch name, one combined-status read, and one
    check-runs page per 100 runs on the head. With no forge no reads
    happen and the
    result is empty; both passes only call this when a forge is
    present, so an empty result here never reaches the gate (the
    gate's disabled state is ``branch_green=None``, never ``{}``).
    The cache lives within one pass only.
    """
    if cache is None:
        cache = {}
    result = {}
    calls = 0
    for repo in sorted(set(repos)):
        if repo in cache:
            result[repo] = cache[repo]
            continue
        if gate_forge is None:
            continue
        try:
            green = gate_forge.default_branch_green(repo)
        except Exception:
            green = None
        else:
            if green is None:
                green = BRANCH_UNKNOWN
            elif green == forge.RUNNING:
                green = BRANCH_RUNNING
        cache[repo] = green
        result[repo] = green
        calls += 1
    return result, calls


def branch_unknown_repos(branch_green) -> list:
    """Sorted repos in the gate map with no default-branch signal. Pure.

    Only BRANCH_UNKNOWN entries (the forge saw neither a status nor a
    check run); running (BRANCH_RUNNING) and unreadable (None) entries
    never land here. Both passes report these so the operator sees them.
    """
    if branch_green is None:
        return []
    return sorted(repo for repo, green in branch_green.items() if green == BRANCH_UNKNOWN)


def branch_running_repos(branch_green) -> list:
    """Sorted repos in the gate map whose checks are still running. Pure.

    Only BRANCH_RUNNING entries (runs in flight, no completed red);
    running never pauses the gate, and both passes report these once
    per repository so a busy branch is visibly being watched.
    """
    if branch_green is None:
        return []
    return sorted(repo for repo, green in branch_green.items() if green == BRANCH_RUNNING)


def branch_reading_line(branch_green) -> str | None:
    """One `default branch: <repo> <reading>, ...` line, else None. Pure.

    The pass summary's one line naming every driven repository's
    default-branch reading: green, red, running, unreadable, or
    unknown. None (gate disabled) or an empty map prints no line.
    """
    if not branch_green:
        return None
    parts = [f"{repo} {word}" for repo, word in sorted(branch_readings(branch_green).items())]
    return "default branch: " + ", ".join(parts)


def branch_green_refusal(repo, number, branch_green) -> str | None:
    """The default-branch skip reason for a fresh start, else None. Pure.

    `branch_green` maps repos to True (green), False (red), None
    (unreadable), BRANCH_UNKNOWN (no signal) or BRANCH_RUNNING
    (still running); None as a whole disables the check. A fresh start
    proceeds on True, on BRANCH_UNKNOWN and on BRANCH_RUNNING (neither
    unknown nor running ever pauses): red pauses it, and an
    unreadable status fails closed for it too, naming the cause in
    the `--plan` reason. Resumes never reach this check.
    """
    if branch_green is None:
        return None
    green = branch_green.get(repo, None)
    if green is True or green == BRANCH_UNKNOWN or green == BRANCH_RUNNING:
        return None
    ref = f"{repo}#{number}"
    if green is False:
        return f"{ref}: default branch is red, fresh start refused"
    return f"{ref}: default branch status unreadable, fresh start refused"


def gate(
    candidate,
    *,
    read_labels,
    hold_label,
    live,
    limits,
    quota_source,
    ledger,
    now,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    finished=None,
    agent_roles=None,
    agent_states=None,
    agent_tickets=None,
    reviews=None,
    fix_threshold=None,
    area_rows=(),
    area_prefix="",
    area_hold_until_merged=True,
    area_fail_open=False,
    area_cap=1,
    area_caps=None,
    claims_by_key=None,
    live_keys=None,
    blocked_states=None,
    branch_green=None,
    held_worktrees=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    operators=None,
) -> Gated:
    """The section 3 gate order for one candidate, cheapest first. Pure.

    Row state first (missing, non-open with closed reading as merged,
    a merged linked pull for every kind before external ownership,
    then external, withdrawn: the merged branch only fires on rows the
    pass listed pulls for, so an external row the listing skipped logs
    externally owned, never merged), then the dependency block (a
    stored `blocked_by` ref to an open same-repo ticket, or to another
    repository or an unresolvable ref, skips with code `blocked`,
    naming the blocker; closed same-repo tickets release it), then claim
    routing by request kind against the row's holder, then the foreign
    worktree hold (`held_worktrees` maps (repo, number) to the live
    foreign unit holding the ticket's worktree, skipping as
    foreign-held instead of a fresh start), then the reviewer
    and fix-round readiness from `finished` ({(repo, number): (agent id,
    role, outcome)} for the newest finished entry per ticket), then the
    review threshold and the linked-pull check, then the hold and
    decision labels, then the host load (fresh starts only, unknown load
    never blocks below the blind-pass limit, then refuses like any
    other load gate), then admission, then the quota gate. A review
    proceeds only for PR-ready rows: unclaimed with a finished worker
    behind them, whose id the reviewer passes as its author, or claimed
    by that finished worker itself, which the reviewer takes over. Rows
    reviewed since the last work are merge-ready and ignored, and a fix
    round requested after the fix already landed is skipped. An
    unclaimed row whose latest review record (`reviews`, keyed by
    (repo, number)) approves with no finding at or above
    `fix_threshold` is merge-ready too: no fix round opens for lows,
    and no fresh start launches on approved work. A ticket whose
    issue is closed, or whose linked pull merged since the claim start
    (or with no claim behind it), is withdrawn with reason `merged`:
    no new round of any kind starts on it, claimed or not, while a
    running unit is never stopped by this verdict. A pull merged
    before the claim start reads as landed-before-this-round: a
    reopened ticket picked up again keeps its round. A ticket with
    no claim withdraws on any merged link. A pull closed without
    merging is not merged: the ticket still needs its round. None
    (the default)
    reads the shared default threshold, so the gate follows it past
    import time; a falsy value falls back the same way. A finished reviewer
    with outcome `ok` and no review record for the ticket is a protocol
    failure, never a finding: the row skips with code `review-missing`
    for every kind, so no worker, fix round or re-review starts on it.
    With no review map (`reviews` None) the check cannot run and the
    row gates as before. A fresh start on an
    unclaimed row with an open linked pull (`row.pulls`, listed once
    per repository when the rows were built) is refused, naming every
    open pull: the pull, not a new worker, carries the ticket. With
    exactly one open pull and a finished worker behind the row
    (`released_worker`: its claim was released before a reviewer took
    it), the request becomes a `review` naming that worker instead,
    unless the latest record is already merge-ready or the pull is
    outside work (`outside_pull_reason` against `operators`, the
    repo's maintainer logins; none given reads every pull as outside). Research rows skip both
    linked-pull checks (unreadable and open): a research ticket
    finishes as a Findings comment, so it never waits for a pull
    request. A `review` requested on a research row is refused, and a
    finished research holder never takes over as a reviewer: the
    research finish settles those rows instead. The row pulls are the one
    linked-pull source the policies read too, so the two never
    disagree and the check costs no second lookup. Later in this order
    the default-branch gate refuses fresh `start` and `research`
    rounds when the repo's default branch reads red or unreadable
    (no signal and running never pause; see below). After it the area limit
    refuses kind `start` only (a
    fix or resume
    reclassified as a fresh start on an unclaimed row counts as a
    start) when the overlapping holders in the same project's driven
    set reach the area's limit (`area_cap`, or the longest matching
    `area_caps` override): a live claim holds, as does an open
    linked pull while `area_hold_until_merged`, and unreadable pulls
    hold too, failing closed, unless `area_fail_open` reads claim-held
    areas only. Claimed resume, fix and review rounds bypass it, and an
    empty `area_prefix` disables it. A fix or
    resume behind a reviewer holder (from `agent_roles`, resolved to
    its registry entry by ticket through the one resolver, since a
    drive-id holder never names a unit-name entry) skips with the
    claim kept, matching the claiming pass, so `--plan` prints the
    verdict the real pass would print. Every input is plain data or an
    injected seam (`read_labels`); nothing is launched,
    claimed or written. With no pulls on the row the linked-pull check
    reads the recorded board review instead, which is what a
    pulls-less `--plan` builds: without a pulls index it contacts no
    tracker, so a card the board shows in review at last sync still
    refuses a fresh start. A finished
    worker whose newest entry ended `failed` or `timed-out` never
    hands to a reviewer: the row diverts to a worker `resume` with
    the failure named (`worker_resumes`, `drive.worker_resume_max`
    and `drive.worker_resume_backoff_s` bound the attempts; a resume
    inside the backoff window skips with code `worker-retry` naming
    its next try, and a spent budget still gates as `resume` so the
    claiming pass can hold the row for the maintainer). Unreadable
    pulls (None) refuse every kind instead, failing closed like the
    hold labels, so a hold label sitting only on a linked pull is
    never missed; the first read error rides the row and names the
    cause in the skip. The default-branch gate above refuses fresh
    `start` and `research` rounds when the repo's default branch reads
    red or unreadable (`branch_green`, `{repo: True | False | None |
    BRANCH_UNKNOWN | BRANCH_RUNNING}` once per pass, cached within
    the pass; None as a whole disables the check): red and unreadable
    both refuse the fresh start with code `branch-green`, while
    BRANCH_UNKNOWN (no signal at all on the head) and BRANCH_RUNNING
    (runs in flight, no completed failure) never pause and are
    reported instead. Claimed resume, fix and review rounds bypass
    it, so in-flight work can land the fix.
    """
    if candidate.request is None:
        row = candidate.row
        ref = f"{row.repo}#{row.number}" if row is not None else "unknown"
        return _skip(
            candidate, "start", "row", f"{ref}: withdrawn by this pass's eligibility, skipped"
        )
    request = candidate.request
    ref = f"{request.repo}#{request.number}"
    row = candidate.row
    if row is None:
        return _skip(candidate, request.kind, "row", f"{ref}: no store row, skipped as withdrawn")
    if row.state != "open":
        if row.state == "closed":
            return _skip(
                candidate,
                request.kind,
                "row",
                f"{ref}: merged (state is closed, not open), skipped",
            )
        return _skip(
            candidate, request.kind, "row", f"{ref}: state is {row.state}, not open, skipped"
        )
    merged = eligibility.merged_pull(row)
    if merged is not None:
        return _skip(
            candidate,
            request.kind,
            "row",
            f"{ref}: pull #{merged.number} is merged, not a fresh round, skipped",
        )
    if row.external:
        return _skip(candidate, request.kind, "row", f"{ref}: externally owned, skipped")
    refused = blocked_refusal(row, blocked_states)
    if refused is not None:
        return _skip(candidate, request.kind, "blocked", refused)
    if request.kind == "review" and iface.RESEARCH in (row.labels or ()):
        return _skip(
            candidate,
            request.kind,
            "row",
            f"{ref}: research tickets never take a reviewer, skipped",
        )

    holder = row.agent or ""
    kind = route_kind(request.kind, holder)
    resume_max = worker_resume_max if worker_resume_max is not None else DEFAULT_WORKER_RESUME_MAX
    resume_backoff = (
        worker_resume_backoff_s
        if worker_resume_backoff_s is not None
        else DEFAULT_WORKER_RESUME_BACKOFF_S
    )
    failure_reason = None
    if holder:
        newest = (finished or {}).get((row.repo, row.number))
        takes_over = (
            request.kind in ("start", "review")
            and is_managed_agent(holder)
            and newest is not None
            and _finished_agent(newest) == holder
            and _finished_role(newest) != reviewrecord.REVIEWER_ROLE
            and iface.RESEARCH not in (row.labels or ())
        )
        failed_outcome = failed_worker_outcome(holder, row.repo, row.number, finished)
        if takes_over and failed_outcome is not None:
            planned = worker_resume_plan(
                worker_resumes,
                row.repo,
                row.number,
                holder,
                now=now,
                resume_max=resume_max,
                backoff_s=resume_backoff,
            )
            if planned[0] == "wait":
                _, wait_s, attempt = planned
                return _skip(
                    candidate,
                    "resume",
                    "worker-retry",
                    f"{ref}: worker `{holder}` failed ({failed_outcome}), "
                    f"resume {attempt} of {resume_max}, "
                    f"next try in {needsyou.format_span(wait_s)}",
                )
            if planned[0] == "exhausted":
                kind = "resume"
                failure_reason = (
                    f"{ref}: worker `{holder}` failed ({failed_outcome}), "
                    f"resumes exhausted ({planned[1]} of {resume_max}), "
                    "held for the maintainer"
                )
            else:
                kind = "resume"
                failure_reason = (
                    f"{ref}: worker `{holder}` failed ({failed_outcome}), "
                    f"resume {planned[1]} of {resume_max}"
                )
        elif takes_over:
            kind = "review"
        elif request.kind in admission.FRESH_KINDS:
            return _skip(
                candidate,
                kind,
                "claim",
                f"{ref}: already claimed by `{holder}`, start refused",
            )
        elif request.kind == "review":
            return _skip(
                candidate,
                kind,
                "claim",
                f"{ref}: worker `{holder}` still holds the claim, review waits for release",
            )
        elif not is_managed_agent(holder):
            return _skip(
                candidate,
                kind,
                "claim",
                f"{ref}: foreign claim by `{holder}`, never touched",
            )
    held_by = (held_worktrees or {}).get((row.repo, row.number))
    if held_by is not None:
        return _skip(
            candidate,
            kind,
            "claim",
            f"{ref}: claimed by a foreign launcher, unit `{held_by}` holds the worktree, "
            "start refused",
        )

    newest = (finished or {}).get((row.repo, row.number))
    if _review_missing(holder, newest, reviews, (row.repo, row.number)):
        return _skip(
            candidate,
            kind,
            "review-missing",
            f"{ref}: reviewer finished without a review record, review missing, skipped",
        )

    if not holder and request.kind in admission.WAITING_KINDS:
        newest = (finished or {}).get((row.repo, row.number))
        if request.kind == "review":
            if newest is None:
                return _skip(
                    candidate,
                    kind,
                    "row",
                    f"{ref}: no finished worker, nothing to review, skipped",
                )
            if _finished_role(newest) == reviewrecord.REVIEWER_ROLE:
                return _skip(
                    candidate,
                    kind,
                    "row",
                    f"{ref}: already reviewed since the last work, merge-ready, skipped",
                )
        elif newest is not None and _finished_role(newest) == prompts.WORKER_ROLE:
            return _skip(
                candidate,
                kind,
                "row",
                f"{ref}: fix already landed, skipped",
            )

    if not holder and request.kind in ("start", *admission.WAITING_KINDS):
        newest = (finished or {}).get((row.repo, row.number))
        if newest is None or _finished_role(newest) == reviewrecord.REVIEWER_ROLE:
            record = _merge_ready_record(reviews, (row.repo, row.number), fix_threshold)
            if record is not None:
                return _skip(
                    candidate,
                    kind,
                    "row",
                    f"{ref}: latest review {record.get('verdict')} wants no fix round, "
                    "merge-ready, skipped",
                )

    if row.pulls is None and iface.RESEARCH not in (row.labels or ()):
        cause = getattr(row, "pulls_error", "") or ""
        detail = f" ({cause})" if cause else ""
        return _skip(
            candidate, kind, "row", f"{ref}: linked pulls unreadable, {kind} refused{detail}"
        )
    handoff = None
    handoff_reason = ""
    if not holder and kind == "start" and iface.RESEARCH not in (row.labels or ()):
        opened = eligibility.open_pulls(row.pulls)
        if len(opened) == 1:
            handoff = released_worker((finished or {}).get((row.repo, row.number)))
        if handoff is not None:
            outside = outside_pull_reason(opened[0], operators)
            if outside is not None:
                return _skip(
                    candidate, kind, "row", f"{ref}: {outside}, not a fresh start, skipped"
                )
            record = _merge_ready_record(reviews, (row.repo, row.number), fix_threshold)
            if record is not None:
                return _skip(
                    candidate,
                    kind,
                    "row",
                    f"{ref}: latest review {record.get('verdict')} wants no fix round, "
                    "merge-ready, skipped",
                )
            kind = "review"
            handoff_reason = (
                f"{ref}: unclaimed, worker `{handoff}` finished with "
                f"{_named_pulls(opened)} open, reviewer takes over"
            )
        elif opened:
            verb = "is" if len(opened) == 1 else "are"
            return _skip(
                candidate,
                kind,
                "row",
                f"{ref}: {_named_pulls(opened)} {verb} open, not a fresh start, skipped",
            )
        elif row.board_review:
            return _skip(
                candidate,
                kind,
                "row",
                f"{ref}: board shows in review at last sync, not a fresh start, skipped",
            )

    if kind in admission.FRESH_KINDS:
        refusal = branch_green_refusal(row.repo, row.number, branch_green)
        if refusal is not None:
            return _skip(candidate, kind, "branch-green", refusal)

    if kind == "start" and area_prefix:
        refusal = area_refusal(
            row,
            area_rows or (),
            prefix=area_prefix,
            hold_until_merged=area_hold_until_merged,
            fail_open=area_fail_open,
            area_cap=area_cap,
            area_caps=area_caps,
            claims_by_key=claims_by_key,
            live_keys=live_keys,
        )
        if refusal is not None:
            return _skip(candidate, kind, "area", refusal)

    held = hold.reason(
        read_labels,
        (row.repo, row.number),
        [(row.repo, pull.number) for pull in row.pulls or ()],
        hold_label=hold_label,
    )
    if held is not None:
        return _skip(candidate, kind, "hold", held)
    if iface.NEEDS_DECISION in (row.labels or ()):
        return _skip(
            candidate,
            kind,
            "hold",
            f"{ref}: carries {iface.NEEDS_DECISION}, waiting on the maintainer, never started",
        )

    if kind in admission.FRESH_KINDS:
        described = f"{kind} {candidate.project} {row.repo}#{row.number}"
        refusal = admission.load_refusal(
            load_per_cpu,
            admission.DEFAULT_MAX_LOAD_FACTOR if max_load_factor is None else max_load_factor,
            described=described,
            unknown_passes=unknown_passes,
            max_unknown_passes=max_unknown_passes,
        )
        if refusal is not None:
            return _skip(candidate, kind, admission.LOAD, refusal)

    decided = admission.admit(
        admission.Request(project=candidate.project, repo=row.repo, ticket=row.number, kind=kind),
        admission.State(live=sorted(live)),
        limits,
    )
    if not decided.allowed:
        return _skip(candidate, kind, decided.code, decided.reason)

    shut = quota.gate(
        roles=sorted(quota_source.chains),
        chains=quota_source.chains,
        ledger=ledger,
        now=now,
        stale_after=quota_source.stale_after,
        low_pct=quota_source.low_pct,
        unknown_blocks=quota_source.unknown_blocks,
    )
    if shut["shut"]:
        blocked = shut["blocked"]
        roles = ", ".join(f"role {name!r} ({blocked[name]['state']})" for name in sorted(blocked))
        return _skip(candidate, kind, QUOTA_CODE, f"{ref}: quota refuses {roles}: skipped")

    if (
        kind in ("resume", "fix")
        and holder_role(
            holder,
            row.repo,
            row.number,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            agent_roles=agent_roles,
        )
        == reviewrecord.REVIEWER_ROLE
    ):
        return _skip(
            candidate,
            kind,
            "claim",
            f"{ref}: reviewer `{holder}` still holds the claim, fix waits for release",
        )

    if kind == "start" and request.kind in ("resume", "fix"):
        reason = f"{ref}: {request.kind} on an unclaimed ticket, fresh start instead"
    elif kind == "research":
        reason = f"{ref}: unclaimed, fresh research start"
    elif kind == "start":
        reason = f"{ref}: unclaimed, fresh start"
    elif kind == "review":
        if holder:
            reason = f"{ref}: worker `{holder}` finished, reviewer takes over"
        else:
            reason = handoff_reason or f"{ref}: unclaimed, review slot"
    elif kind == "resume":
        reason = (
            failure_reason
            if failure_reason is not None
            else f"{ref}: resume on managed holder `{holder}`"
        )
    else:
        reason = f"{ref}: fix round on managed holder `{holder}`"
    if decided.total >= decided.effective:
        reason += f"; total full but {candidate.project} below its floor"
    return Gated(
        project=candidate.project,
        repo=row.repo,
        number=row.number,
        kind=kind,
        verdict=kind,
        reason=reason,
        code="",
    )


class ForeignRepoError(Exception):
    """A gated candidate names a repo its project does not drive (exit 4)."""

    exit_code = 4


@dataclass(frozen=True)
class Candidate:
    """One row of the candidate table: what the pass would consider."""

    project: str
    repo: str
    number: int
    kind: str
    verdict: str
    reason: str


def _freeze_item_state(tracker_factory):
    """Item states through the pass's tracker factory, for the until gate."""

    def item_state(repo, number):
        return tracker_factory(repo).item(repo, number).state

    return item_state


def _release_freeze(freeze_path, pause_path, tracker_factory, out):
    """End a freeze whose until tickets all read merged. True when released.

    Read-only when no freeze stands, when it names no gate, or when no
    tracker factory can check the gate: then the pause holds. A merged
    gate removes the freeze (and the pause it owns); the pass then
    re-reads the pause file, so an operator pause still holds it.
    An unreadable or half-removed freeze keeps the pause, so the next
    pass retries instead of starting on broken state.
    """
    try:
        record = freeze.read_freeze(freeze_path)
        if record is None or not record["until"] or tracker_factory is None:
            return False
        released = freeze.try_release(freeze_path, pause_path, _freeze_item_state(tracker_factory))
    except (freeze.FreezeError, OSError):
        return False
    if not released:
        return False
    print(f"freeze ended: {', '.join(record['until'])} merged, resuming", file=out)
    return True


#: How long the installed timer waits after one pass ends before it
#: starts the next: the default `drive.period`, baked into the unit at
#: install time. Changing the setting takes a reinstall; a hand-edited
#: unit keeps working until one overwrites it.
TIMER_GAP = "5min"


def _nonblank_period(value):
    """One timer gap's shape, for the settings layer: a non-blank string.

    The settings layer names the file and key around this rule. The
    value renders verbatim into the installed `OnUnitInactiveSec=`
    line, so a blank gap would install a timer that never wakes, and a
    control character would bake a malformed unit that fails only later
    at daemon-reload: both fail here, exit 4, before anything is
    written. Every whitespace-separated token must be a systemd
    timespan (a number with an optional unit like `5min`), so a typo
    such as `5 bananas` or `-5min` fails here too instead of at
    daemon-reload.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"must be a non-blank timer gap, not {value!r}")
    if any(_is_control_or_separator(ch) for ch in value):
        raise ValueError(f"must be a non-blank timer gap without control characters, not {value!r}")
    if any(ch in value for ch in "*?:/,") or not any(ch.isdigit() for ch in value):
        raise ValueError(
            f"must be a systemd timespan gap like '5min', not {value!r} "
            "(OnCalendar cadences such as '*:0/5' are no longer accepted)"
        )
    if any(drivestate.TIMESPAN_TOKEN.fullmatch(token) is None for token in value.split()):
        raise ValueError(
            f"must be a systemd timespan gap like '5min', not {value!r} "
            "(OnCalendar cadences such as '*:0/5' are no longer accepted)"
        )
    return value


def _is_control_or_separator(char):
    """Whether `char` could break the single `OnUnitInactiveSec=` line it renders into.

    Every Unicode control or format character (category C) is refused,
    and so are the line and paragraph separators (U+2028 is Zl, not C,
    but splits the unit the same way a newline does): the seam fails
    closed on the whole class instead of an ASCII enumeration.
    """
    category = unicodedata.category(char)
    return category.startswith("C") or category in ("Zl", "Zp")


settings.register(
    "drive.period",
    str,
    TIMER_GAP,
    "systemd timespan the installed timer waits after one pass ends before it starts the next",
    check=_nonblank_period,
)

SERVICE_TIMEOUT_START_SEC = drivestate.SERVICE_TIMEOUT_START_SEC


class TimerError(ValueError):
    """A timer unit could not be written, read back or enabled (exit 4)."""

    exit_code = 4


def service_text(korapy_bin=TIMER_KORAPY_BIN) -> str:
    """The shipped service unit: one `korapy drive` pass, then exit. Pure.

    `korapy_bin` is the binary the unit starts; the default is the
    `make install` location. The pass itself never installs or enables
    anything: only the explicit `install-timer` step writes units. The
    start timeout kills a hung pass instead of freezing dispatch. The
    failure hook starts the fail unit, so a pass that exits non-zero
    for any reason but "nothing to do" is announced even when the loop
    cannot report itself. The unit carries the unit binary's directory
    on PATH: a user unit inherits the user manager's thin PATH (no
    per-user bin dir), so without it the pass would find `korapy` but
    no bare reader or runtime binary it spawns, while a shell on the
    same host works.
    """
    return (
        "[Unit]\n"
        "Description=korapy dispatch pass (one shot, exits when done)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={korapy_bin} drive\n"
        f"{drivestate.unit_path_line(korapy_bin)}"
        f"OnFailure={FAIL_SERVICE_NAME}\n"
        f"TimeoutStartSec={SERVICE_TIMEOUT_START_SEC}\n"
    )


def fail_service_text(korapy_bin=TIMER_KORAPY_BIN) -> str:
    """The shipped failure unit: record one failed pass, then exit. Pure.

    The manager starts it through the service's `OnFailure=` hook, so
    it only ever runs after a pass failed. It reads the last pass end
    from the journal and records a failed-pass episode through the
    same announce path as a starved fleet; a pass end of 0 or 1 (or no
    newer pass end at all) exits 1 with nothing recorded, as does a
    lock-contended pass (exit 2 writes no pass end) whose holder still
    runs. No `[Install]` section: nothing ever enables it, only the
    failure hook starts it. The unit carries the unit binary's
    directory on PATH through the shared `drivestate.unit_path_line`,
    like the drive unit, so a later bare-binary spawn keeps working
    under the user manager's thin PATH.
    """
    return (
        "[Unit]\n"
        "Description=korapy dispatch pass failure reporter (one shot, exits when done)\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={korapy_bin} drive note-failure\n"
        f"{drivestate.unit_path_line(korapy_bin)}"
    )


def timer_text(period=None) -> str:
    """The shipped timer unit: start a pass once the gap after the last one ends. Pure.

    `period` is the `OnUnitInactiveSec=` gap; None renders the shipped
    default. A blank period, one with control characters, or an old
    `OnCalendar` cadence raises `TimerError` (exit 4): the seam fails
    closed no matter which caller passes it. There is no catch-up: a
    pass that outlasts the gap delays the next one instead of stacking
    behind it.
    """
    if period is not None:
        try:
            _nonblank_period(period)
        except ValueError as err:
            raise TimerError(str(err)) from None
    return (
        "[Unit]\n"
        "Description=run the korapy dispatch pass on its schedule\n"
        "\n"
        "[Timer]\n"
        f"OnUnitInactiveSec={TIMER_GAP if period is None else period}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


#: The systemd user unit dir, the unit paths and the failure-hook
#: verdict: the one resolvers in `korapy.drivestate`, aliased here
#: like the timer names above, so the install step and the doctor read
#: the same files the manager acts on.
timer_dir = drivestate.timer_dir
unit_paths = drivestate.unit_paths
fail_unit_path = drivestate.fail_unit_path
failure_hook_problem = drivestate.failure_hook_problem


def _timer_systemctl(args, run):
    """Run one `systemctl --user` step of the install: raise on failure.

    A dead bus or a missing binary raises `units.Unreachable` (exit 3);
    any other failure raises `TimerError` (exit 4) naming the step.
    The seam raise maps through the shared `units.run_step`, so this
    step and the dashboard-API install widen together.
    """
    argv = ["systemctl", "--user", *args]
    proc = units.run_step(run, argv, TIMER_TIMEOUT_S)
    if proc.returncode == 127:
        detail = (proc.stderr or "").strip() or "systemctl not found (exit 127)"
        raise units.Unreachable(f"cannot run {cmdtext.render(argv)}: {detail}")
    if proc.returncode != 0:
        tail = ((proc.stderr or "").strip().splitlines() or ["failed"])[-1]
        if "failed to connect to bus" in tail.lower() or "no medium found" in tail.lower():
            raise units.Unreachable(f"cannot run {cmdtext.render(argv)}: {tail}")
        raise TimerError(f"cannot run {cmdtext.render(argv)}: {tail}")


def install_timer(
    *, env=None, run=units.default_run, korapy_bin=TIMER_KORAPY_BIN, period=None
) -> tuple:
    """Install and enable the user timer: the one explicit operator step.

    Writes the service, timer and failure-reporter units, reloads the
    manager, then `enable --now` the timer. Returns the (service,
    timer, changed) triple: `changed` tells whether any unit text
    moved, so a reinstall over identical units skips the reload while
    still ensuring the timer is enabled and started, and a reinstall
    after an upgrade (for example a service unit predating the PATH
    line) rewrites the stale unit and reports the change. Only this
    function writes or enables units: passes never call it, and the
    CLI reaches it only through `korapy drive install-timer`.
    `period` is the `OnUnitInactiveSec=` gap baked into the timer unit
    (None keeps the shipped default); the install-timer step resolves
    it from the `drive.period` setting. A blank, control-character,
    or calendar-shaped period raises `TimerError` before anything is
    written. The unit dir is created through `paths.ensure_dir`, so it
    stays owner-only whatever the umask is.
    """
    timer = timer_text(period)
    service = service_text(korapy_bin)
    fail = fail_service_text(korapy_bin)
    directory = timer_dir(env)
    try:
        paths.ensure_dir(directory)
    except OSError as err:
        raise TimerError(f"cannot create {directory}: {err}") from None
    service_path, timer_path = unit_paths(env)
    fail_path = fail_unit_path(env)
    wanted = ((service_path, service), (timer_path, timer), (fail_path, fail))
    try:
        current = {}
        for path, _text in wanted:
            try:
                with open(path, encoding="utf-8") as handle:
                    current[path] = handle.read()
            except FileNotFoundError:
                current[path] = None
    except OSError as err:
        raise TimerError(f"cannot read the timer units: {err}") from None
    changed = any(current[path] != text for path, text in wanted)
    if changed:
        try:
            for path, text in wanted:
                paths.atomic_write_text(path, text)
        except OSError as err:
            raise TimerError(f"cannot write the timer units: {err}") from None
        _timer_systemctl(["daemon-reload"], run)
    _timer_systemctl(["enable", "--now", TIMER_NAME], run)
    return service_path, timer_path, changed


def _default_live(registered, *, mapping=None, git=None):
    """Live (project, repo, number) triples from units and the registry.

    Repos are store keys through the one short-to-tracker resolver, so
    the admission repo cap counts the same repo the gate request
    names. Each triple resolves under its own project, so two projects
    naming the same short name count their own tracker repos. A short
    name no entry maps keeps itself, exactly as before.
    `mapping` is the pass's one per-project short-to-tracker map (a
    flat map reads as the project-less fallback); with none, this
    reads its own from the project roots through `git` (the origin
    seam, defaulting to the real runner).
    """
    mapping = _resolved_maps(registered, mapping, syncli.git if git is None else git)
    return {
        (project, *project_tracker_key(project, (repo, number), mapping))
        for project, repo, number in launch.admission_state(
            registered,
            units.list_units,
            registry.config(),
            "",
            trees=registry.host_trees(registered=registered),
        )
    }


def production_load_inputs(resolved):
    """`(load_per_cpu, max_load_factor, max_unknown_passes)` for this pass's gates.

    `resolved` is the host settings the pass already loaded: the factor
    and the blind-pass limit are checked (an unusable one raises
    admission.LimitsError naming it, so the pass refuses instead of
    gating on a made-up number) and the load reads live through
    `pressure` (unknown reads as None, which never blocks below the
    blind-pass limit). Only production calls this; tests inject plain
    data.
    """
    return (
        pressure.production_read().load_per_cpu,
        admission.check_load_factor(resolved["admission.max_load_factor"]),
        admission.check_unknown_passes(resolved["admission.max_unknown_passes"]),
    )


def _default_host_inputs(registered):
    """The admission limits and hold label from the host settings."""
    resolved = settings.load(root=None)
    return (
        projects.limits(
            registered,
            total_cap=resolved["admission.total_cap"],
            repo_cap=resolved["admission.repo_cap"],
            reserve=admission.check_reserve(resolved["admission.reserve_for_resumes"]),
        ),
        resolved["board.hold_label"],
    )


def _project_quota(project, pool):
    """One project's quota input from its declared profiles and the pool.

    The declarations validate here (exit 4 naming the value), then the
    gate reads the union of every declared profile's chains per role:
    the pre-launch check cannot resolve per-ticket layers, so it covers
    every chain any ticket could resolve to, and the launch re-resolves
    exactly (exit 75 when the ticket's own profile is exhausted). With
    no profiles declared the chains are empty, so the gate passes them.
    The freshness bound comes from the shared helper over the pool
    providers those chains name, never a second resolver.
    """
    resolved = settings.load(root=project.root)
    parsed = profiles.validate(resolved.profiles, pool)
    chains: dict[str, list[str]] = {}
    for profile in parsed.values():
        for role, chain in profile.models.items():
            known = chains.setdefault(role, [])
            for entry in chain:
                if entry not in known:
                    known.append(entry)
    return QuotaSource(
        chains=chains,
        stale_after=quota.stale_after_for(chains, pool),
        low_pct=resolved["quota.low_pct"],
        unknown_blocks=resolved["quota.unknown_blocks"],
    )


def union_quota_chains(registered, pool):
    """Union of every registered project's quota chains, for the refresh age.

    The refresh threshold derives from the strictest stale bound over
    this union (see `quota.refresh_after_for`). A project whose
    profiles fail to validate is skipped here; the gate rebuilds it
    the same way and reports the problem there.
    """
    union: dict[str, list[str]] = {}
    for project in registered or ():
        try:
            source = _project_quota(project, pool)
        except settings.SettingsError:
            continue
        for role, chain in source.chains.items():
            entries = union.setdefault(role, [])
            for entry in chain or ():
                if entry not in entries:
                    entries.append(entry)
    return union


def stale_quota_providers(pool, ledger, now, *, refresh_after_s) -> list:
    """Names in pool order whose ledger entry needs a fresh read. Pure.

    A provider needs one when it has no entry, when its last attempt
    (a successful `read_at` or a recorded failure's `at`) is older
    than `refresh_after_s`, or when its entry names no usable
    timestamp: without one the entry can never prove freshness, so it
    reads. A non-numeric age reads everything: the pass leans toward
    fresh data, never toward none.
    """
    try:
        age = float(refresh_after_s)
    except (TypeError, ValueError):
        age = 0.0
    base = ledger if isinstance(ledger, dict) else {}
    readings = base.get("readings", {}) or {}
    if not isinstance(readings, dict):
        readings = {}
    stale = []
    for provider in pool or ():
        name = getattr(provider, "name", provider)
        entry = readings.get(name)
        stamp = None
        if isinstance(entry, dict):
            if isinstance(entry.get("windows"), dict):
                stamp = entry.get("read_at")
            elif "error" in entry:
                stamp = entry.get("at")
        if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
            stale.append(name)
            continue
        try:
            old = now - float(stamp)
        except (TypeError, ValueError):
            stale.append(name)
            continue
        if not old <= age:
            stale.append(name)
    return stale


def refresh_stale(pool, ledger, now, *, refresh_after_s, load_reader=accounts.load_reader):
    """Re-read every stale provider through the reader seam.

    Returns `(ledger, results)`: `results` maps each refreshed name to
    its `(ok, detail)` exactly as `quotacli.refresh` reports them.
    Only stale providers are read, each at most once per pass. A
    reader that fails, times out, or does not build records its
    trimmed error in the ledger like the `quota refresh` verb does,
    and never raises: one bad provider must not stop the pass. The
    read is read-only toward the provider: it records windows or a
    failure, and never posts a mark.
    """
    fresh, results = ledger, {}
    for name in stale_quota_providers(pool, ledger, now, refresh_after_s=refresh_after_s):
        try:
            fresh, seen = quotacli.refresh(pool, fresh, now, only=name, load_reader=load_reader)
        except Exception as err:  # noqa: BLE001 - a bad reader must not stop the pass
            detail = quota_ledger.failure_note(err)
            try:
                fresh = quota_ledger.record_failure(fresh, name, detail, now)
            except quota_ledger.LedgerError:
                continue
            seen = {name: (False, detail)}
        results.update(seen)
    return fresh, results


def store_labels(store, now, *, pull_labels=None):
    """A `read_labels` seam over cached issues and optional live pull reads.

    Only issue rows exist in the store, so a pull read without a live
    reader fails closed like a missing row: the hold gate skips instead of
    passing a ticket whose pull labels it could not see. Linked pulls
    themselves never live in the store; the pass reads them through the
    `index_for` seam, which lists each repository once, and the rows
    carry them.
    """

    def read(kind, repo, number):
        if kind == "pr" and pull_labels is not None:
            return pull_labels(repo, number)
        if kind != "issue":
            raise board.StoreError(f"unknown item {repo}#{number}: no pull rows in the store")
        found, _ = store.item(repo, number, now=now)
        if found is None:
            raise board.StoreError(f"unknown item {repo}#{number}")
        return list(found.labels or [])

    return read


def _driven_union(driven) -> set:
    """Every tracker repo some registered project drives. Pure.

    The one union over the pass's `driven` map (each entry through
    the one `driven_repos` resolver): candidate selection counts a row
    foreign against it, and both passes read review records only for
    rows inside it, so a row outside every project's repositories
    never reaches the review-record lookup. None (nothing drives
    anything) reads as the empty set.
    """
    union = set()
    for repos in (driven or {}).values():
        union |= set(repos)
    return union


def review_records_for(items, *, read, err):
    """{(repo, number): latest review record} for rows with one on file.

    `read` is the injected review-record reader ((repo, number) ->
    record or None, for example a `reviewrecord.store_reader` over the
    pass's short-to-tracker map); a row it cannot read counts as
    having no record, exactly as before. A row it refuses (an
    unresolvable repository, any other lookup failure) is one loud
    line on `err` naming the key, never a silent gap: an empty result
    means no records, not swallowed exceptions. The pass builds this
    map once from its rows and the gate reads it, so the record files
    are listed once per pass, not once per candidate. Callers pass
    only rows in a repository the pass drives, so a foreign row never
    reaches `read`.
    """
    found = {}
    for item in items or ():
        try:
            record = read(item.repo, item.number)
        except Exception as exc:
            print(
                f"korapy drive: cannot read the review record for "
                f"{item.repo}#{item.number} ({exc})",
                file=err,
            )
            continue
        if record is not None:
            found[(item.repo, item.number)] = record
    return found


def production_review_reader(registered, *, git, mapping=None):
    """A `review_records_for` read over the store's tracker-repo keys.

    Returns the reader that finds each row's record under its short
    session dir, so the loop sees what the reviewer wrote. `mapping`
    is the pass's one per-project short-to-tracker map
    (`production_repo_maps`): every builder in one pass gets the same
    one, so a config edit between them cannot make two joins disagree;
    with none, the builder resolves its own. The reader itself is fed
    `(short, tracker)` pairs, so a tracker repo from a project whose
    short name another project also names still finds its record
    under that short name. Raises SettingsError for bad registry
    or project settings, like the sibling production builders: the
    pass refuses instead of gating blind. A record the drive cannot
    prove (no drive-started reviewer session behind it, via
    `reviewrecord.proving_leaf`) reads as no record: the loop only
    ever sees what a reviewer it started wrote, so a forged record
    lands the ticket back in `review-missing` (and one reprompt)
    instead of wedging it as merge-ready.
    """
    mapping = _resolved_maps(registered, mapping, git)
    pairs = _local_pairs(mapping)
    read = reviewrecord.store_reader(pairs)

    def proven(repo, number):
        # An unresolvable key raises naming it, like the reader itself.
        short = reviewrecord.local_repo(repo, pairs)
        record = read(repo, number)
        if record is None:
            return None
        if reviewrecord.proving_leaf(record, short, number) is None:
            return None
        return record

    return proven


def _review_missing(holder, newest, reviews, key) -> bool:
    """Whether the gate skips this ticket as `review-missing`. Pure.

    The gate's skip and `missing_review_records` share this check, so
    the skip verdicts and the once-per-pass log line agree: the row is
    unheld, the newest finished entry names a reviewer with outcome
    `ok`, the review map exists, and the ticket has no record. Short
    entries read as unreviewed, never as missing.
    """
    return (
        not holder
        and newest is not None
        and _finished_role(newest) == reviewrecord.REVIEWER_ROLE
        and _finished_outcome(newest) == "ok"
        and reviews is not None
        and key not in reviews
    )


def needs_reprompt(holder, newest, reviews, key, reprompted) -> bool:
    """Whether a recordless finished reviewer gets one resume. Pure.

    The gate's skip and the reprompt decision share `_review_missing`,
    so a ticket the gate did not skip as `review-missing` never
    reprompts; `reprompted` is the set of (repo, number) keys with a
    reprompt mark on file (plus any resumed earlier in the pass), and
    a marked ticket never reprompts again. The step seeds the set
    from the reviewer leaf's mark file, so the set and the file
    cannot disagree: one fact, one place. Exactly one resume per
    reviewer session is fixed loop behavior, like the existing
    takeover rule, not operator tuning.
    """
    return _review_missing(holder, newest, reviews, key) and key not in (reprompted or ())


#: The empty resume mark inside one reviewer session leaf. A file
#: directly under the ticket root is refused: `prompts` reads any
#: direct child file as a legacy generation-0 session, so the mark
#: lives inside the reviewer leaf, where neither half of
#: `ticket_sessions` nor `latest_record` ever sees it.
REPROMPT_MARK = ".reprompted"

#: The reviewer author block's worker-id spelling, parsed back from the
#: finished reviewer leaf's stored prompt.
_AUTHOR_PREFIX = "written by agent `"


def parse_review_author(text) -> str:
    """The worker id a reviewer prompt names as the change's author. Pure.

    Reads back the id `reviewer_author_block` wrote (`written by agent
    \\`<id>\\``): the reviewer passes it as `review record --author`,
    and the record refuses a self-review. A prompt without the block
    names no author, so the resume is refused and the skip stands.
    """
    body = text if isinstance(text, str) else ""
    start = body.find(_AUTHOR_PREFIX)
    if start < 0:
        return ""
    start += len(_AUTHOR_PREFIX)
    end = body.find("`", start)
    if end <= start:
        return ""
    return body[start:end].strip()


def reprompt_message(repo, number, commit, author) -> str:
    """The message a review-record resume carries into the session. Pure.

    The exact command comes from the one builder
    (`prompts.review_record_command`), never a second copy, with the
    head pinned to the ticket branch tip and the author pinned to the
    pre-takeover worker id; the verdict is left to the reviewer.
    """
    command = prompts.review_record_command(repo, number, commit, author)
    return (
        f"Your review of {repo}#{number} finished without a review record: "
        "a prose verdict alone is not a review. Record the commit you "
        f"reviewed with the exact command:\n\n{command}\n\n"
        "Run the command, then end your turn with the record path it prints."
    )


def _write_reprompt_mark(mark) -> bool:
    """Write the resume mark; False when it cannot be written.

    A mark that cannot be written fails closed: the skip stands, no
    resume is requested, and the pass never reprompts without a mark.
    """
    try:
        paths.atomic_write_text(mark, "")
    except OSError:
        return False
    return True


def _remote_tip(clone, branch, run):
    """The remote tip sha of `branch`, or "" when missing or unreadable.

    An unexpected runner error reads as unreadable too: the pin and
    both revalidations fail closed for the ticket instead of aborting
    the pass.
    """
    try:
        sha, _proc = push.remote_head(clone, "origin", branch, run=run)
    except Exception:
        return ""
    return sha


def _reprompt_mark_for(repo, number, reviewer, *, tgt, sessions_root):
    """(mark, None) for the finished reviewer session leaf, or (None, refusal).

    Confirms that the newest reviewer session, which resume will open,
    started the finished unit. Unit generations count across roles;
    session generations count only within a role. Any failure
    is a `(outcome, reason)` refusal and the skip stands.
    """
    if tgt is None:
        return (
            None,
            (
                f"refused: {repo}#{number} has no launch target",
                "the ticket has no launch target",
            ),
        )
    try:
        prefix = projects.unit_prefix(tgt.root, tgt.resolved)
    except (KeyError, TypeError, AttributeError, settings.SettingsError) as err:
        return None, (f"refused: {err}", "the unit prefix is unreadable")
    parsed = units.parse_unit(prefix, reviewer or "")
    if parsed is None:
        return None, (
            "refused: the reviewer session is unknown",
            "the reviewer session is unknown",
        )
    try:
        session_dir = prompts.newest_session(
            tgt.repo, number, reviewrecord.REVIEWER_ROLE, root=sessions_root
        )
        if session_dir is not None and reviewer in units.started_units(session_dir):
            return os.path.join(session_dir, REPROMPT_MARK), None
    except (paths.PathError, units.UnitsError, ValueError) as err:
        return None, (f"refused: {err}", "the reviewer session is unknown")
    return None, (
        "refused: the reviewer session is unknown",
        "the reviewer session is unknown",
    )


def _reprompt_leaf_current(number, reviewer, *, tgt, mark, sessions_root) -> bool:
    """Whether the verified reviewer leaf is still the resume target. Reads only.

    Re-resolves the newest reviewer session and confirms it is the leaf
    the mark verified (the same dir) and still records the finished
    unit. A newer reviewer leaf owned by another unit, a rewritten
    units log, or an unreadable one (a non-UTF-8 log decodes as
    ValueError, which `started_units` does not wrap) reads as False,
    so the caller keeps the skip instead of resuming the wrong session
    or crashing the pass.
    """
    try:
        current = prompts.newest_session(
            tgt.repo, number, reviewrecord.REVIEWER_ROLE, root=sessions_root
        )
    except paths.PathError:
        return False
    if current is None or current != os.path.dirname(mark):
        return False
    try:
        return reviewer in units.started_units(current)
    except (units.UnitsError, ValueError):
        return False


def _reprompt_one(repo, number, reviewer, *, title, tgt, mark, run):
    """The refusal or the pinned resume plan for one recordless reviewer.

    Runs the per-ticket checks and pins the head: the stored prompt's
    author (never the same-pass capture, and never the finished
    reviewer itself), the ticket branch, and the remote tip read
    fresh. The mark file is re-checked here (the caller gates on
    `needs_reprompt` against the same file first): a mark landing
    between the two reads refuses rather than double-resuming. Any
    failure is a `(outcome, reason)` refusal and the skip stands;
    success is `("ok", tip, branch, message, mark)`, and the caller
    revalidates the tip and the reviewer leaf before it resumes.
    """
    if os.path.isfile(mark):
        return "refused: already reprompted", "already reprompted"
    try:
        with open(os.path.join(os.path.dirname(mark), "prompt.md"), encoding="utf-8") as handle:
            prompt = handle.read()
    except (OSError, ValueError):
        # ValueError is the non-UTF-8 leaf: decoding raises
        # UnicodeDecodeError, a ValueError, not OSError.
        return "refused: the reviewer prompt is unreadable", "the reviewer prompt is unreadable"
    author = parse_review_author(prompt)
    if not author:
        return (
            "refused: the reviewer prompt names no author",
            "the reviewer prompt names no author",
        )
    if reviewrecord.is_self_review({"reviewer": reviewer, "author": author}):
        return (
            "refused: the author is the reviewer itself",
            "the author is the reviewer itself",
        )
    try:
        branch = worktrees.branch_for(
            number, title or f"{repo}#{number}", template=tgt.branch_template
        )
    except worktrees.WorktreeError as err:
        return f"refused: {err}", "the ticket branch is unknown"
    tip = _remote_tip(tgt.clone, branch, run)
    if not tip:
        return (
            "refused: the branch tip is unreadable",
            "the branch tip is unreadable",
        )
    message = reprompt_message(repo, number, tip, author)
    return ("ok", tip, branch, message, mark)


def reprompt_missing_reviews(
    missing,
    *,
    finished,
    reviews,
    titles,
    resolve,
    sessions_root=None,
    run=None,
    resume=None,
    out=None,
) -> dict:
    """Resume each recordless reviewer once so it can record. Returns outcomes.

    `missing` is the pass's `missing_review_records` list; `finished`
    the newest finished entry per ticket, `reviews` its latest record
    map, `titles` its row titles, and `resolve(repo, number)` the
    launch target (or None when the ticket has none). The remote tip
    reads through `push.remote_head` over `run` (None reads the host),
    the mark lives in the reviewer leaf under `sessions_root` (None
    reads the host default), and `resume(repo, number, tgt, message,
    expect_session=leaf)` relaunches the pinned reviewer leaf. With
    no `resume` seam nothing is read or written: the skips stand,
    exactly as before.

    Per ticket: resolve the mark, refuse through `needs_reprompt`
    when marked, pin the tip, revalidate the tip and the reviewer
    leaf before the resume (a move or a newer leaf spends no mark
    and no resume), write the mark, resume through the seam with the
    verified leaf pinned (a refusal keeps the skip, and a newer leaf
    landing after the recheck refuses inside the resume instead of
    opening the wrong session), then revalidate after (a move just
    proceeds: the mark is spent and the next pass orders a fresh
    review of the new tip). Every refusal fails closed to today's
    skip, and the pass never crashes on one ticket's cause. One line
    per attempted ticket goes to `out`. At most three remote reads
    per missing ticket; zero tracker or forge calls.
    """
    outcomes = {}
    if resume is None:
        return outcomes
    stream = out if out is not None else io.StringIO()
    reprompted = set()
    for repo, number, reviewer in missing or ():
        key = (repo, number)
        newest = (finished or {}).get(key)
        try:
            tgt = resolve(repo, number)
            mark, refusal = _reprompt_mark_for(
                repo, number, reviewer, tgt=tgt, sessions_root=sessions_root
            )
        except Exception as err:
            # Fail closed for this ticket only: an unexpected resolve
            # or mark error (beyond the refusals `_reprompt_mark_for`
            # returns) never aborts the pass for the tickets behind it.
            outcomes[key] = f"refused: reprompt refused ({err})"
            print(
                f"{repo}#{number}: review reprompt refused (reprompt refused ({err})), skipped",
                file=stream,
            )
            continue
        if refusal is not None:
            outcome, reason = refusal
            outcomes[key] = outcome
            print(f"{repo}#{number}: review reprompt refused ({reason}), skipped", file=stream)
            continue
        if os.path.isfile(mark):
            reprompted.add(key)
        if not needs_reprompt("", newest, reviews, key, reprompted):
            reprompted.add(key)
            outcomes[key] = "refused: already reprompted"
            print(
                f"{repo}#{number}: review reprompt refused (already reprompted), skipped",
                file=stream,
            )
            continue
        try:
            planned = _reprompt_one(
                repo,
                number,
                reviewer,
                title=(titles or {}).get(key),
                tgt=tgt,
                mark=mark,
                run=run,
            )
        except Exception as err:
            # Fail closed for this ticket only: an unexpected planning
            # error (beyond the refusals `_reprompt_one` returns) never
            # aborts the pass for the tickets behind it.
            outcomes[key] = f"refused: reprompt refused ({err})"
            print(
                f"{repo}#{number}: review reprompt refused (reprompt refused ({err})), skipped",
                file=stream,
            )
            continue
        if planned[0] != "ok":
            outcome, reason = planned
            outcomes[key] = outcome
            print(f"{repo}#{number}: review reprompt refused ({reason}), skipped", file=stream)
            continue
        _ok, tip, branch, message, mark = planned
        again = _remote_tip(tgt.clone, branch, run)
        if not again or again != tip:
            outcomes[key] = "refused: the branch moved"
            print(
                f"{repo}#{number}: review reprompt refused (the branch moved), skipped",
                file=stream,
            )
            continue
        if not _reprompt_leaf_current(
            number, reviewer, tgt=tgt, mark=mark, sessions_root=sessions_root
        ):
            outcomes[key] = "refused: the reviewer session changed"
            print(
                f"{repo}#{number}: review reprompt refused (the reviewer session changed), skipped",
                file=stream,
            )
            continue
        if not _write_reprompt_mark(mark):
            outcomes[key] = "refused: the reprompt mark is unwritable"
            print(
                f"{repo}#{number}: review reprompt refused "
                "(the reprompt mark is unwritable), skipped",
                file=stream,
            )
            continue
        try:
            resume(repo, number, tgt, message, expect_session=os.path.dirname(mark))
        except launch.SessionChangedError:
            outcomes[key] = "refused: the reviewer session changed"
            print(
                f"{repo}#{number}: review reprompt refused (the reviewer session changed), skipped",
                file=stream,
            )
            continue
        except Exception as err:
            outcomes[key] = f"refused: resume refused ({err})"
            print(
                f"{repo}#{number}: review reprompt refused (resume refused ({err})), skipped",
                file=stream,
            )
            continue
        reprompted.add(key)
        after = _remote_tip(tgt.clone, branch, run)
        short = reviewrecord.commit_id(tip)
        if after and after != tip:
            outcomes[key] = "resumed-tip-moved"
            print(
                f"{repo}#{number}: resumed reviewer `{reviewer}` to record commit {short}, "
                f"but the branch moved to {reviewrecord.commit_id(after)}: "
                "a fresh review of the new tip follows on the next pass",
                file=stream,
            )
            continue
        outcomes[key] = "resumed"
        print(
            f"{repo}#{number}: resumed reviewer `{reviewer}` to record commit {short}",
            file=stream,
        )
    return outcomes


def missing_review_records(finished, reviews, rows, *, driven=None) -> list:
    """[(repo, number, agent)] finished reviewers (outcome ok) with no record. Pure.

    `finished` is the newest finished entry per ticket, `reviews` the
    latest record per ticket, `rows` the {(repo, number): row} map with
    the pass's releases applied. Only rows the gate could have skipped
    as `review-missing` list: the row must be known, open, internally
    owned, unheld, and in a repository some registered project drives,
    so a kept claim (a live unit, a failed release write), a non-open
    or externally owned row, a row outside every project's
    repositories, and a ticket with no row never log. With no review
    map (`reviews` None) the check cannot run and nothing is missing.
    A non-`ok` outcome is not a protocol failure and never lists.
    `driven` is the pass's {project name: tracker repos it drives} map;
    with None every repo reads as driven, so unscoped callers keep
    today's behavior. Sorted for a stable once-per-pass log line.
    """
    if finished is None or reviews is None:
        return []
    union = None if driven is None else _driven_union(driven)
    found = []
    for (repo, number), newest in finished.items():
        if union is not None and repo not in union:
            continue
        row = (rows or {}).get((repo, number))
        if row is None or row.state != "open" or row.external:
            continue
        if not _review_missing(row.agent or "", newest, reviews, (repo, number)):
            continue
        found.append((repo, number, _finished_agent(newest)))
    return sorted(found)


def log_missing_reviews(out, finished, reviews, rows, *, driven=None) -> int:
    """Print the once-per-pass missing-record lines. Returns the count.

    One line per ticket from `missing_review_records`, naming the
    ticket and the finished reviewer id. Both passes call this after
    gating with the pass's released rows and the pass's `driven` map,
    so the line and the `review-missing` skip verdicts agree.
    """
    count = 0
    for repo, number, agent in missing_review_records(finished, reviews, rows, driven=driven):
        print(
            f"{repo}#{number}: reviewer finished without a review record (`{agent}`), "
            "review missing, skipped",
            file=out,
        )
        count += 1
    return count


def pulls_index_for(tracker_factory):
    """A per-repo pulls index over the pass's trackers.

    Each call lists the repo's open pull requests plus its merged
    pull requests updated since `merged_since` once and files them by
    linked ticket as `LinkedPull` rows for the pass's row building.
    The pass always bounds the closed listing (`merged_since_for`):
    the cutoff is the older of the oldest live claim start and the
    horizon behind the pass (the horizon alone when nothing is
    claimed, never past the hard maximum), so a merge newer than a
    live claim lists instead of starting a fresh round on landed
    work, except merges older than the hard maximum. A repo with no
    tracker reads as no linked
    pulls; a tracker failure
    propagates, and the pass map marks the repo's tickets unreadable
    instead of starting blind.
    """

    def index_for(repo, budget, *, merged_since=None):
        try:
            tracker = tracker_factory(repo)
        except KeyError:
            return {}, 0, True
        found = tracker.pulls_index(repo, budget, merged_since=merged_since)
        return (
            {
                number: tuple(
                    LinkedPull(
                        number=item.number,
                        state=item.state,
                        updated_at=getattr(item, "updated_at", 0.0),
                        merged_at=getattr(item, "merged_at", 0.0),
                        author=item.author,
                        from_fork=item.from_fork,
                    )
                    for item in pulls
                    if getattr(item, "kind", "pr") == "pr"
                )
                for number, pulls in found.by_issue.items()
            },
            found.calls,
            found.complete,
        )

    return index_for


def pulls_check_needed(row, *, hold_label) -> bool:
    """Whether the pass must list pulls before deciding this row. Pure.

    Only tickets the gate could still decide need the listing: an open,
    internally owned ticket no maintainer holds. Anything else skips before
    the gate ever reads row pulls (closed, external, held, waiting on
    the maintainer, foreign-claimed), so listing for it would spend GitHub
    calls no verdict uses. Any managed-held ticket needs the listing:
    `fix` and `resume` proceed with the holder, while a `start` or
    `review` on a live-claimed row whose finished worker matches is
    reclassified to `review` (takeover) and then reads the row pulls
    too. Without the listing that takeover would proceed blind,
    missing an open linked pull or a tracker outage.
    """
    if row is None or row.state != "open" or row.external:
        return False
    labels = tuple(row.labels or ())
    if hold.labels_held(labels, hold_label):
        return False
    if (
        iface.NEEDS_DECISION in labels
        or iface.NEEDS_TRIAGE in labels
        or iface.NEEDS_HARDWARE in labels
    ):
        return False
    holder = row.agent or ""
    if not holder:
        return True
    return is_managed_agent(holder)


def linked_pulls_map(keys, index_for, *, max_calls, errors=None, claims_by_key=None, now: float):
    """{(repo, number): linked pulls} for these tickets, one listing per repo.

    The pass's one linked-pull source: the row builders (eligibility
    and gating) read from this map, so the policies and the gate see
    the same pulls with no second lookup. Each repo lists its open
    pull requests plus its merged pull requests updated since the
    cutoff behind its tickets (`merged_since_for`: the older of the
    oldest live claim start and the horizon behind `now`, the
    horizon alone when nothing is claimed, never past the hard
    maximum) once, and every ticket looks itself up
    in that listing; a ticket in no listing reads as carrying no
    pulls. An unreadable repo maps its tickets to None, and readers
    fail those tickets closed; a ticket the listing reads as empty
    maps to (). When `errors` is given, the first error string per
    unreadable ticket is recorded there, so the rows built from the
    map can name the cause. `max_calls` caps the listing calls for the
    pass: repos past the cap map to None with a "pulls lookup
    limited" cause. `now` carries the pass time and is required
    (keyword-only, no default): the closed-pull listing is always
    bounded by it, and an omitted one fails instead of paging history
    unbounded.
    Returns (found, calls, limited).
    """
    by_repo: dict = {}
    for key in dict.fromkeys(keys):
        by_repo.setdefault(key[0], []).append(key[1])
    found: dict = {}
    calls = 0
    limited = False
    remaining = max(0, max_calls)
    for repo in sorted(by_repo):

        def refuse(cause):
            for number in by_repo[repo]:
                found[(repo, number)] = None
                if errors is not None:
                    errors.setdefault((repo, number), cause)

        if remaining <= 0:
            limited = True
            refuse(f"pulls lookup limited at {max_calls} call(s)")
            continue
        # The cutoff computes outside the listing's try: a missing pass
        # time fails the map instead of dissolving into one repo's
        # refusal with a confusing cause.
        cutoff = merged_since_for(repo, by_repo[repo], claims_by_key, now=now)
        try:
            by_issue, used, complete = index_for(repo, remaining, merged_since=cutoff)
        except Exception as exc:
            refuse(str(exc) or type(exc).__name__)
            continue
        calls += used
        remaining -= used
        if not complete:
            limited = True
            refuse(f"pulls lookup limited at {max_calls} call(s)")
            continue
        for number in by_repo[repo]:
            found[(repo, number)] = tuple(by_issue.get(number, ()))
    return found, calls, limited


def research_comments_for(tracker_factory):
    """A per-ticket comments reader over the pass's trackers.

    Each call reads one ticket's comment bodies through its tracker's
    one `comments` seam: the only new GitHub reads the research finish
    adds, spent in the pass that already lists the ticket's pulls. A
    repo with no tracker, or a failed read, raises, and the map below
    marks that ticket unreadable instead of settling blind.
    """

    def comments_for(repo, number):
        tracker = tracker_factory(repo)
        return tracker.comments(repo, number)

    return comments_for


def _comments_with_labels_fallback(comments_for, labels_tracker_factory):
    """`comments_for` that also reads board repos through a labels tracker.

    The pass's trackers read comments for their own variant only, and
    the board variant has no comment seam, so an answered board ticket
    would never settle. The fallback keeps the primary reader first:
    only a missing seam (`AttributeError`) reads through the labels
    tracker, and every tracker failure still propagates like before.
    """

    def comments_with_fallback(repo, number):
        try:
            return comments_for(repo, number)
        except AttributeError:
            return labels_tracker_factory(repo).comments(repo, number)

    return comments_with_fallback


def research_comments_map(keys, comments_for, *, errors=None):
    """{(repo, number): comment bodies} for these tickets.

    The pass's one comment source for the research finish and the
    answer settlement: one read per ticket through `comments_for`.
    Each read spends through the tracker's own capped runner, so a
    ticket past a spent slice maps to None with the spent cause and
    settles nothing (its claim or followup waits for a later pass),
    while the other tickets still read. An unreadable ticket maps to
    None, and readers fail those rows closed (the claim stays held
    for a later pass); when `errors` is given, the first error string
    per unreadable ticket is recorded there, so the log line can name
    the cause. A rate-limited read propagates: like any other tracker
    outage it stops the pass instead of settling blind while the same
    pass keeps launching into further rate limits.
    """
    found: dict = {}
    for key in dict.fromkeys(keys):
        repo, number = key
        try:
            found[key] = list(comments_for(repo, number))
        except iface.TrackerRateLimited:
            raise
        except Exception as exc:
            found[key] = None
            if errors is not None:
                errors.setdefault(key, str(exc) or type(exc).__name__)
    return found


def driving_project(driven, repo) -> str:
    """The project a finding on `repo` is reported to. Pure.

    The one resolver from a driven repo to its project: `driven` is
    {project name: tracker repos it drives}, and the first sorted
    project driving the repo wins. A repo no project drives resolves
    to "", and the settlement records that finding nowhere.
    """
    for project in sorted((driven or {})):
        if repo in (driven or {})[project]:
            return project
    return ""


#: The floor of every active project's read share, in REST calls: a
#: feed page, a pulls listing and an audit re-read for at least one
#: repo, so a light project still syncs something every pass while
#: the heavy projects divide the remainder by weight.
READ_SHARE_FLOOR = 10

#: The marker of a spent read share in a sync error line: the only
#: text `RestBudget.wrap` refuses with, so the sync can tell a spent
#: share from a genuine tracker failure.
SHARE_SPENT_MARKER = "rest budget spent"

#: The marker of the shared bucket's loop-share refusal in a sync
#: error line: the pacer fails loop-class reads that would dip into
#: the reserve kept for agent calls, so a line carrying this reads as
#: share starvation too, even when the project's own slice is intact.
LOOP_SHARE_MARKER = "loop share exhausted"


def _checked_weight(name, weight):
    """`weight` as a usable share weight, else ValueError. Pure."""
    if isinstance(weight, bool) or not isinstance(weight, (int, float)):
        raise ValueError(f"read share weight for {name!r} must be a number, not {weight!r}")
    if not math.isfinite(weight) or weight < 0:
        raise ValueError(f"read share weight for {name!r} must be zero or more")
    return float(weight)


def read_allowance_shares(weights, total, *, floor=READ_SHARE_FLOOR) -> dict:
    """The pass's read allowance divided between projects, in calls. Pure.

    `weights` maps each active project (no entry means idle: its
    allowance is borrowed by the active projects) to its
    `[resources]` weight, read through the one weight resolver; `total`
    is the pass's allowance (`drive.rest_max_calls`); `floor` is the
    per-project minimum, so none is starved. Shares follow weights
    over the remainder past every floor; the leftover calls go to the
    largest fractional shares, ties by name, so the division sums to
    `total`. A total below every floor still gives each project its
    floor: overspending the cap beats starving a project outright.
    """
    if isinstance(total, bool) or not isinstance(total, int) or total < 1:
        raise ValueError(f"read allowance total must be a positive integer, not {total!r}")
    if isinstance(floor, bool) or not isinstance(floor, int) or floor < 0:
        raise ValueError(f"read share floor must be zero or more, not {floor!r}")
    checked = {name: _checked_weight(name, weight) for name, weight in dict(weights or {}).items()}
    if not checked:
        return {}
    shares = dict.fromkeys(checked, floor)
    remaining = total - floor * len(checked)
    if remaining <= 0:
        return shares
    whole = math.fsum(checked.values())
    if whole <= 0:
        exact = {name: remaining / len(checked) for name in checked}
    else:
        exact = {name: remaining * weight / whole for name, weight in checked.items()}
    taken = {name: int(exact[name]) for name in checked}
    leftover = remaining - sum(taken.values())
    ranked = sorted(checked, key=lambda name: (taken[name] - exact[name], name))
    for name in ranked[:leftover]:
        taken[name] += 1
    return {name: shares[name] + taken[name] for name in checked}


def sync_order_for(registered):
    """Per-project `drive.sync_order`: `{name: order}`.

    The one resolver for the stated sync order, so the claiming pass
    and the plan agree: lower syncs first, ties keep the given
    sequence and the default keeps the registration order. It reads
    each project's settings file, like the area configs do. A project
    whose settings fail to load is left out of the map and reads as
    the default: the same broken file already fails the pass
    elsewhere, so this reader adds no second problem for it.
    """
    orders = {}
    for project in registered or ():
        try:
            resolved = settings.load(root=project.root)
        except settings.SettingsError:
            continue
        orders[project.name] = resolved["drive.sync_order"]
    return orders


def _checked_order(name, order):
    """`order` as a usable sync position, else ValueError. Pure."""
    if isinstance(order, bool) or not isinstance(order, int):
        raise ValueError(f"sync order for {name!r} must be an integer, not {order!r}")
    return order


def ordered_projects(names, *, orders=None, starved_first=()) -> list:
    """Project names in pass order: stated order, starved first. Pure.

    The base order is the stated one (lower `drive.sync_order`
    first, ties keeping the given sequence); without positions the
    given sequence stands, so callers pass the registration order.
    Projects starved of their read share in the previous pass move to
    the front in the record's order, so passes that starve the same
    set alternate who runs first instead of repeating the same loser
    by position (the reader hands the record order already rotated).
    Unknown names in either map are ignored, never invented.
    """
    base = list(names or ())
    if orders:
        checked = {name: _checked_order(name, order) for name, order in orders.items()}
        base = sorted(base, key=lambda name: checked.get(name, DEFAULT_SYNC_ORDER))
    if isinstance(starved_first, str):
        raise ValueError(f"starved projects must be names, not {starved_first!r}")
    try:
        wanted = list(starved_first or ())
        starred = set(wanted)
    except TypeError:
        raise ValueError(f"starved projects must be names, not {starved_first!r}") from None
    known = set(base)
    front = [name for name in dict.fromkeys(wanted) if name in known]
    return front + [name for name in base if name not in starred]


def _sync_targets(repos, driven, project_order=None) -> list:
    """`[(project, repo)]` in pass order for one sync walk. Pure.

    Projects run in the given order (driven projects missing from it
    follow sorted by name); repos sort within their project. Repos no
    project drives sync first under "", so a mis-scoped row surfaces
    before the shares spend instead of hiding behind them. That group
    stays uncapped (no slice watches ""), like its pull reads, which
    take the fallback runner: a spent share elsewhere never collapses
    an undriven repo's lines the way it does for a mapped project.
    """
    order = list(project_order) if project_order is not None else sorted(driven)
    seen = set(order)
    sequence = [name for name in order if name in driven]
    sequence += [name for name in sorted(driven) if name not in seen]
    by_project: dict = {}
    for repo in repos:
        by_project.setdefault(driving_project(driven, repo), []).append(repo)
    targets = []
    if "" in by_project:
        targets.extend(("", repo) for repo in sorted(by_project.pop("")))
    for name in sequence:
        if name in by_project:
            targets.extend((name, repo) for repo in sorted(by_project.pop(name)))
    for name in sorted(by_project):
        targets.extend((name, repo) for repo in sorted(by_project[name]))
    return targets


def _starved_first_names(path) -> list:
    """Projects the last pass starved of reads, rotated, else [].

    Reads the record file: a missing file reads as no starvation (no
    pass has recorded any yet); an unreadable or corrupt one reads as
    none too, so the pass still syncs in its stated order and the
    doctor fails closed on the same file. Names keep the record's
    order with the first-served moved last, so passes that starve the
    same set alternate who runs first instead of repeating the same
    loser by position.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    starved = raw.get("starved")
    if not isinstance(starved, dict):
        return []
    names = list(starved)
    return names[1:] + names[:1]


def settle_research(
    store,
    tracker_factory,
    due,
    *,
    live_units=None,
    now,
    out=None,
    err=None,
    events=None,
    record_event=None,
):
    """Release settled research claims, label the answered ones. Returns freed.

    `due` is `research.settlements` rows: claimed research tickets
    whose finished worker left a verdict in the comments. A row with
    findings releases its claim and gains the `researched` label, and
    its finding is reported through `record_event`; a row without
    findings releases bare, so the ticket is startable again instead
    of waiting on a reviewer that never comes. The label write goes
    first and direct, like the decision writes: on `TrackerError` the
    claim is kept with a logbook line and retried on a later pass,
    never released unlabeled. Rows with a live unit keep their claim
    whatever the comments say. Every release appends its journal
    entry (tagged with cause `research`) when `events` is a list, and races
    under the pass (`Claimed`)
    are left held with a logbook line, never retried. `record_event`
    is `(project, repo, number, findings)` for each answered row; the
    project rides the settlement itself, resolved by the pass through
    `driving_project` where the project context still exists, and a
    settlement with no project records nothing. A failed event record
    warns and the release still stands: the comment and the label
    carry the finding, the event only surfaces it.
    """
    stream = out if out is not None else io.StringIO()
    trouble = err if err is not None else io.StringIO()
    live = set(live_units or ())
    released: dict = {}
    for item in due or ():
        key = (item.repo, item.number)
        ref = f"{item.repo}#{item.number}"
        if key in live:
            print(
                f"{ref}: finished research `{item.agent}` with a live unit, claim kept", file=stream
            )
            continue
        tracker = None
        if tracker_factory is not None:
            try:
                tracker = tracker_factory(item.repo)
            except KeyError:
                print(
                    f"{ref}: no tracker for this repo, research unsettled, claim kept", file=stream
                )
                continue
        if item.has_findings:
            if tracker is None:
                print(
                    f"{ref}: no tracker for this repo, research unsettled, claim kept", file=stream
                )
                continue
            try:
                tracker.add_label(item.repo, item.number, iface.RESEARCHED)
            except Exception as problem:
                print(f"{ref}: researched label refused ({problem}), claim kept", file=stream)
                continue
            if record_event is not None:
                project = getattr(item, "project", "") or ""
                if not project:
                    print(
                        f"{ref}: no driving project, finding recorded nowhere",
                        file=stream,
                    )
                else:
                    try:
                        record_event(project, item.repo, item.number, item.findings)
                    except Exception as problem:  # noqa: BLE001 - surfacing never stops the pass
                        print(
                            f"{ref}: finding event refused ({problem}), release stands",
                            file=trouble,
                        )
        try:
            current = store.claim_of(item.repo, item.number)
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"{ref}: research claim unreadable ({problem}), left held", file=stream)
            continue
        if current is None or not current.agent or current.agent != item.agent:
            print(f"{ref}: research claim changed under the pass, left held", file=stream)
            continue
        try:
            store.release(item.repo, item.number, item.agent, current.epoch, now=now)
        except board.Claimed:
            print(f"{ref}: research release raced a re-claim, left held", file=stream)
            continue
        except (board.ExternalItem, board.StoreError, sqlite3.Error) as problem:
            print(f"{ref}: research release refused ({problem}), left held", file=stream)
            continue
        if item.has_findings:
            print(
                f"{ref}: findings posted, released finished research `{item.agent}` as researched",
                file=stream,
            )
        else:
            print(
                f"{ref}: no Findings comment, released finished research `{item.agent}`, "
                "open for a fresh start",
                file=stream,
            )
        if events is not None:
            events.append(
                {
                    "event": "release",
                    "at": now,
                    "ticket": ref,
                    "agent": item.agent,
                    "cause": "research",
                }
            )
        released[key] = item.agent
    return released


def answer_followups(items, comments_by_key):
    """The answered tickets still owing a followup, in sorted order. Pure.

    One `(repo, number, action)` triple per open ticket whose newest
    maintainer answer (`answer.marker_line`) is on file and whose
    `needs-decision` label is already gone: `"close"` when the picked
    option names closing, else `"resume"`. Tickets still carrying
    `needs-decision` wait on the maintainer, closed tickets are done,
    and tickets with no answer comment owe nothing. Unreadable
    comments (None, or a missing key) settle nothing: without the
    answer there is no proof either way, so the followup waits for a
    later pass. Answered tickets act within one pass through the
    settlement below, so a no-code close stops holding its area at
    once instead of refusing the next ticket indefinitely.
    """
    from korapy import answer as answer_mod

    due = []
    for item in items or ():
        if getattr(item, "state", "open") != "open":
            continue
        labels = tuple(getattr(item, "labels", None) or ())
        if iface.NEEDS_DECISION in labels:
            continue
        key = (item.repo, item.number)
        if comments_by_key is None or key not in comments_by_key:
            continue
        comments = comments_by_key[key]
        if comments is None:
            continue
        marker = answer_mod.marker_line(item.repo, item.number)
        action = answer_mod.pending_followup(
            state="open", labels=list(labels), comments=list(comments), marker=marker
        )
        if action is not None:
            due.append((item.repo, item.number, action))
    return sorted(due)


def settle_answers(due, *, tracker_factory, resume_one, events=None, now=0.0, out=None, err=None):
    """Act on answered tickets: close the no-code ones, resume the rest.

    `due` is the `answer_followups` list. A `"close"` ticket closes
    through its tracker (`tracker.close`, idempotent: an already-closed
    ticket reads as done) and journals one `answer-close` event; a
    `"resume"` ticket resumes through `resume_one(repo, number,
    message)`, which refuses (by raising) when the launch path rejects
    it, and journals one `answer-resume` event. A refused close or
    resume is never recorded and journals nothing, so the next pass
    retries it instead of losing the answer. Returns `{"closed": [...],
    "resumed": [...], "refused": [...], "refusal_codes": {...}}`, where
    `refusal_codes` maps a ticket to the `ResumeRefused` code its resume
    raised; any other error carries no code.
    """
    import io as _io

    stream = out if out is not None else _io.StringIO()
    trouble = err if err is not None else _io.StringIO()
    closed = []
    resumed = []
    refused = []
    refusal_codes = {}
    for repo, number, action in due or ():
        ref = f"{repo}#{number}"
        if action == "close":
            tracker = None
            if tracker_factory is not None:
                try:
                    tracker = tracker_factory(repo)
                except KeyError:
                    print(f"{ref}: no tracker for this repo, answer close deferred", file=stream)
                    refused.append((repo, number, "no tracker"))
                    continue
            if tracker is None:
                print(f"{ref}: no tracker for this repo, answer close deferred", file=stream)
                refused.append((repo, number, "no tracker"))
                continue
            try:
                tracker.close(repo, number)
            except iface.TrackerRateLimited:
                raise
            except Exception as problem:
                print(f"{ref}: answer close refused ({problem}), left open", file=stream)
                refused.append((repo, number, f"{problem}"))
                continue
            closed.append((repo, number))
            print(f"{ref}: maintainer answer closes the ticket, no code change", file=stream)
            if events is not None:
                try:
                    events.append({"event": "answer-close", "at": now, "ticket": ref})
                except Exception:
                    pass
        else:
            try:
                resume_one(repo, number, f"{ref}: maintainer answered, resume and finish")
            except Exception as problem:
                print(f"{ref}: answer resume refused ({problem}), left held", file=trouble)
                refused.append((repo, number, f"{problem}"))
                if isinstance(problem, ResumeRefused):
                    refusal_codes[(repo, number)] = problem.code
                continue
            resumed.append((repo, number))
            print(f"{ref}: maintainer answered, worker resumed", file=stream)
            if events is not None:
                try:
                    events.append({"event": "answer-resume", "at": now, "ticket": ref})
                except Exception:
                    pass
    return {
        "closed": closed,
        "resumed": resumed,
        "refused": refused,
        "refusal_codes": refusal_codes,
    }


#: The proceeding kinds the summary counts after starts, in order.
SUMMARY_KINDS = admission.WAITING_KINDS

#: The past tense each proceeding kind takes in a non-plan summary.
PAST = {"resume": "resumed", "fix": "fixed", "review": "reviewed"}


def render(
    rows, *, label, plan=True, pulls_calls=0, pulls_limited=False, branch_calls=0, branch_green=None
):
    """The candidate table plus the summary line under `label`.

    Each row names its project, so two projects requesting the same
    ticket print distinguishable lines. The summary counts proceeding
    `start` and `research` rows as starts (research claims and
    launches exactly like a start); other proceeding kinds are named
    separately, and skipped rows count toward no kind. The summary
    also names the GitHub calls the pulls lookup spent (`pulls
    calls`) and the default-branch gate reads spent (`branch-green
    calls`, one gate read per repository, each fanning out to one
    repo-object read, one combined-status read, and one check-runs
    page per 100 runs), so a listing regression is visible at once,
    and flags a lookup that hit its cap (`pulls lookup limited`).
    After the summary, one `default branch:` line names every driven
    repository's reading (green, red, running, unreadable, unknown)
    from `branch_green` (None or empty prints no line), so the reading
    is visible without journal reading.
    """
    lines = []
    for row in rows:
        head = f"{row.project} " if row.project else ""
        lines.append(f"{head}{row.repo}#{row.number}: {row.verdict} ({row.reason})")
    proceeding = [row for row in rows if row.verdict != "skip"]
    starts = sum(1 for row in proceeding if row.kind in admission.FRESH_KINDS)
    started = "would start" if plan else "started"
    summary = f"{label}: {len(rows)} candidate(s), {started} {starts}"
    for kind in SUMMARY_KINDS:
        count = sum(1 for row in proceeding if row.kind == kind)
        if count:
            summary += f", would {kind} {count}" if plan else f", {PAST[kind]} {count}"
    summary += f", pulls calls {pulls_calls}"
    if pulls_limited:
        summary += ", pulls lookup limited"
    summary += f", branch-green calls {branch_calls}"
    lines.append(summary)
    reading = branch_reading_line(branch_green)
    if reading is not None:
        lines.append(reading)
    return "\n".join(lines) + "\n"


def render_json(
    rows,
    *,
    label,
    pulls_calls=0,
    pulls_limited=False,
    branch_calls=0,
    backfill=None,
    triage_release=None,
):
    """The candidate table as a JSON document, same rows as `render`.

    One object per row in table order, plus the pulls accounting and
    the default-branch gate reads the summary line carries, so a
    coordinator parses one shape instead of the table text. `backfill`
    carries the plan preview document when the plan evaluated the
    backfill (absent otherwise, so older readers keep working).
    `triage_release` carries the self-release preview document the
    same way. Pure.
    """
    document = {
        "label": label,
        "candidates": [
            {
                "project": row.project,
                "repo": row.repo,
                "number": row.number,
                "kind": row.kind,
                "verdict": row.verdict,
                "reason": row.reason,
            }
            for row in rows
        ],
        "pulls_calls": pulls_calls,
        "pulls_limited": pulls_limited,
        "branch_calls": branch_calls,
    }
    if backfill is not None:
        document["backfill"] = backfill
    if triage_release is not None:
        document["triage_release"] = triage_release
    return json.dumps(document, sort_keys=True) + "\n"


def _read_inputs(
    store,
    out,
    err,
    *,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    repo_map=None,
):
    """Shared setup for both passes: rows, projects, live state, ledger, limits.

    Returns ((items, registered, live_set, limits, hold_label,
    read_labels, ledger_data, quota_for, pool), None) on success, or
    (None, exit code) when the pass cannot proceed. A project whose
    policy or quota settings fail is not fatal here; that surfaces per
    project in `_gate_all`. `repo_map` is the pass's one
    per-project short-to-tracker map for the admission live set; with
    none, the live set resolves its own.
    """
    try:
        items = store.items()
    except board.StoreError as problem:
        print(f"korapy drive: {problem}", file=err)
        return None, USAGE
    except sqlite3.Error as problem:
        print(f"korapy drive: cannot read the store: {problem}", file=err)
        return None, USAGE
    try:
        registered = (projects_fn or projects.load_all)()
    except projects.ProjectsError as problem:
        print(f"korapy drive: {problem}", file=err)
        return None, USAGE
    try:
        live_set = set(live) if live is not None else _default_live(registered, mapping=repo_map)
    except settings.SettingsError as problem:
        print(f"korapy drive: {problem}", file=err)
        return None, USAGE
    except Exception as problem:
        print(f"korapy drive: cannot read live state: {problem}", file=err)
        return None, UNREACHABLE
    try:
        ledger_data = ledger if ledger is not None else quota_ledger.load()
    except quota_ledger.LedgerError as problem:
        print(f"korapy drive: {problem}", file=err)
        return None, USAGE
    if limits is None or hold_label is None:
        try:
            default_limits, default_hold_label = _default_host_inputs(registered)
        except (settings.SettingsError, admission.LimitsError) as problem:
            print(f"korapy drive: {problem}", file=err)
            return None, USAGE
        if limits is None:
            limits = default_limits
        if hold_label is None:
            hold_label = default_hold_label
    if read_labels is None:
        read_labels = store_labels(store, now)
    quota_for = dict(quotas) if quotas is not None else {}
    if pool is None and any(project.name not in quota_for for project in registered):
        try:
            pool = accounts.providers()
        except accounts.AccountsError as problem:
            print(f"korapy drive: {problem}", file=err)
            return None, USAGE
    return (
        items,
        registered,
        live_set,
        limits,
        hold_label,
        read_labels,
        ledger_data,
        quota_for,
        pool,
    ), None


def board_review_keys(store, items):
    """{(repo, number): recorded in review} for the items. One query each.

    The one builder of the board-review map the rows carry: the store
    keeps the recorded Status verdict outside the items, and
    `status_set_of` is its one resolver for it. A card whose recorded
    derived state is `review` carried an open linked pull at the last
    sync, so a pulls-less plan (one with no pulls index, which lists
    nothing) still refuses a fresh start on it instead of starting
    blind. Any other recorded state, or no record, maps to False. A
    store failure raises, and the caller fails the pass instead of
    gating blind.
    """
    found = {}
    for item in items:
        record = store.status_set_of(item.repo, item.number)
        found[(item.repo, item.number)] = (
            record is not None and record.derived == boardstatus.REVIEW
        )
    return found


def _released_rows(
    items, released, *, pulls_by_key=None, pulls_errors=None, claims_by_key=None, review_by_key=None
):
    """{(repo, number): row} with this pass's releases applied. Pure.

    The gate and the missing-record log read the same map, so a freed
    row gates and logs as unheld while a kept claim gates and logs as
    held. One builder keeps the two from disagreeing on the holder.
    `pulls_by_key` carries the linked pulls the pass read through the
    tracker (None marks an unreadable ticket); with none every row
    reads empty. `pulls_errors` carries the first error per unreadable
    ticket, so the rows name the cause. `claims_by_key` carries each
    claimed ticket's claim start for the merged-pull scope; a released
    row reads as unclaimed, like a row missing from the map. The gate
    reads the same row pulls, so the two never disagree.
    `review_by_key` carries each ticket's recorded board review verdict;
    a released row keeps its record, like a row missing from the map.
    """
    by_key = {
        (row.repo, row.number): row
        for row in eligibility.rows_from_items(
            items,
            pulls_by_key=pulls_by_key,
            pulls_errors=pulls_errors,
            claims_by_key=claims_by_key,
            review_by_key=review_by_key,
        )
    }
    for key in released or ():
        prior = by_key.get(key)
        if prior is not None:
            by_key[key] = replace(prior, agent="", claimed_at=None)
    return by_key


def milestone_first_for(registered):
    """Per-project milestone-first opt-in: ``{name: on}``. Pure lookup.

    The one resolver for the `eligibility.milestone_first` setting, so
    the post-sort and the plan reasons never resolve it twice two ways.
    A project whose settings fail to load is left out of the map and
    reads as opted out, like the area configs: the same broken file
    already fails the pass through the quota settings the main loop
    resolves for that project, so this reader adds no second problem
    for the same file.
    """
    opted = {}
    for project in registered:
        try:
            resolved = settings.load(root=project.root)
        except settings.SettingsError:
            continue
        opted[project.name] = resolved["eligibility.milestone_first"]
    return opted


def ready_labels_for(registered):
    """Per-project `board.ready` label: `({name: label}, {name: error})`. Pure lookup.

    The one resolver for a pass: `_gate_all` resolves once and passes
    each project's value to its policy, so the setting never resolves
    twice two ways in one pass. An empty label reads as opted out: the
    policy selects as before. A project whose settings fail to load is
    left out of the labels map and named in the errors map (its
    `SettingsError`), like the area configs: the pre-pass skips it
    instead of reading it as opted out and spending pulls lookups its
    rows never use, and the main loop skips it too reporting the
    already-captured error (or the same file through the quota read
    when quotas were not pre-seeded), so this reader adds no second
    problem for it.
    """
    labels: dict = {}
    errors: dict = {}
    for project in registered:
        try:
            resolved = settings.load(root=project.root)
        except settings.SettingsError as problem:
            errors[project.name] = problem
            continue
        labels[project.name] = resolved["board.ready"]
    return labels, errors


def hold_labels_for(registered):
    """Per-project `board.hold_label`: `({name: label}, {name: [labels]})`. Pure lookup.

    The one resolver for a pass: the plan and claiming passes resolve
    once and pass each project's value to its policy and gate, so the
    setting never resolves twice two ways in one pass. Each entry
    resolves through the REPO layer (the same layer setup, `new` and
    `doctor` read), so an entry's `[repo.board] hold_label` reaches the
    policy and the gate; a project with no entries reads the top-level
    value. A project whose settings fail to load is left out of both
    maps like the area configs: the caller falls back to the shared
    hold label for it, and the quota read the main loop already does
    reports the same file, so this reader adds no second problem for
    it. A project whose entries disagree has no single label: it stays
    out of the labels map and is named in the disagreements map (`{name:
    sorted labels}`), so the pass skips its rows with one loud problem
    instead of driving them under the wrong label.
    """
    labels = {}
    disagreed = {}
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError:
            continue
        try:
            if names:
                found = {
                    settings.load(root=project.root, repo=name)["board.hold_label"]
                    for name in names
                }
                if len(found) != 1:
                    disagreed[project.name] = sorted(found)
                    continue
                labels[project.name] = found.pop()
            else:
                labels[project.name] = settings.load(root=project.root)["board.hold_label"]
        except settings.SettingsError:
            continue
    return labels, disagreed


def shared_hold_label_problem(registered, git, *, resolved=None) -> str | None:
    """The cross-project hold-label disagreement, or None when every shared repo agrees.

    One claim per `[[repo]]` entry: the entry's tracker repo (through
    the shared `syncli.repo_operators` mapping, the same mapping the
    operator check reads) with the entry's resolved `board.hold_label`
    (the same REPO-layer read `hold_labels_for`, setup, `new` and the
    doctor use). Judged through the shared `syncli.hold_label_disagreement`,
    the same judge the doctor report reads, so the pass and the report
    never disagree. A repo entry that does not resolve, or whose label
    does not load, contributes no claim: the project, repo and quota
    rows already carry those failures. `resolved` maps each registered
    root to its already-resolved entries (every root in `registered`
    must have one; a root with no entry is the problem string naming
    it, never a bare KeyError; with none, the builder resolves its
    own.
    """
    claims = []
    for project in registered:
        if resolved is None:
            try:
                names = settings.repo_names(project.root)
            except settings.SettingsError:
                return None
            entries, problem = syncli.repo_operators(project.root, names, git)
            if problem is not None or entries is None:
                return None
        else:
            try:
                entries = resolved_entries(resolved, project.root)
            except settings.SettingsError as err:
                return str(err)
        for name, (tracker_repo, _ops) in entries.items():
            try:
                label = settings.load(root=project.root, repo=name)["board.hold_label"]
            except settings.SettingsError:
                continue
            claims.append((project.name, tracker_repo, label))
    return syncli.hold_label_disagreement(claims)


def worker_limit(value, default):
    """One worker-resume limit from a settings value, or the default. Pure.

    The one validity rule the pass and `why` share for the resume
    limits: an int (never a bool) reads as configured, anything else as
    the default, so a broken host file degrades to the built-in budget
    in both readers. The registered settings checks already enforce the
    ranges; this only guards unvalidated reads.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def worker_setting(resolved, key, default):
    """One worker-resume limit from the host settings, or the default. Pure reads.

    `resolved` is the `settings.load` result (None when the load
    failed): a missing, unusable or unreadable value reads as the
    default, so a broken host file degrades to the built-in budget
    instead of refusing every failed-worker divert. The failure itself
    is reported by the threshold and pulls resolutions, never here, so
    one broken file never prints the same line twice.
    """
    if resolved is None:
        return default
    try:
        value = resolved[key]
    except (KeyError, settings.SettingsError, TypeError):
        return default
    return worker_limit(value, default)


def backfill_config_for_pass(registered, driven, host=None):
    """`(config, problem)`: the backfill setup this pass releases through.

    The one assembly for the pass and its plan preview: each driven
    project resolves through the one resolver
    (`backfill.resolve_config` over the host config plus its own ops
    root), so a project file and the host file never resolve two ways
    in one pass. Projects that drive no repo resolve nothing: the
    pass would never read their files. Every driven project resolving
    to the same setup returns it; a project whose settings fail to
    load, a mislayered key, or driven projects that disagree is a
    problem string naming it, and the caller refuses with exit 4
    instead of releasing under a setup half the projects did not
    name. With no driven project the host layer alone decides through
    the caller's already-loaded host settings, so a broken host value
    still fails the pass closed without reading the host file twice.
    """
    names = {name for name, repos in (driven or {}).items() if repos}
    configs = {}
    for project in registered or ():
        if project.name not in names:
            continue
        try:
            configs[project.name] = backfill.resolve_config(root=project.root)
        except (backfill.BackfillError, settings.SettingsError, paths.PathError) as problem:
            return None, f"project {project.name}: {problem}"
    if not configs:
        try:
            if host is None:
                return backfill.resolve_config(), None
            return backfill.resolve_config(host), None
        except (backfill.BackfillError, settings.SettingsError, paths.PathError) as problem:
            return None, str(problem)
    found = set(configs.values())
    if len(found) != 1:
        return None, (
            "drive.backfill settings disagree across driven projects "
            f"({', '.join(sorted(configs))}): set them once in the host "
            "config or give every driven project the same values"
        )
    return found.pop(), None


def triage_release_config_for_pass(registered, driven, host=None):
    """`(config, problem)`: the self-release setup this pass releases through.

    The one assembly for the pass and its plan preview: each driven
    project resolves through the one resolver
    (`triagerelease.resolve_config` over the host config plus its own
    ops root), so a project file and the host file never resolve two
    ways in one pass. Projects that drive no repo resolve nothing:
    the pass would never read their files. Every driven project
    resolving to the same setup returns it; a project whose settings
    fail to load, a mislayered key, or driven projects that disagree
    is a problem string naming it, and the caller refuses with exit 4
    instead of releasing under a setup half the projects did not
    name. With no driven project the host layer alone decides through
    the caller's already-loaded host settings, so a broken host value
    still fails the pass closed without reading the host file twice.
    """
    names = {name for name, repos in (driven or {}).items() if repos}
    configs = {}
    for project in registered or ():
        if project.name not in names:
            continue
        try:
            configs[project.name] = triagerelease.resolve_config(root=project.root)
        except (
            triagerelease.TriageReleaseError,
            settings.SettingsError,
            paths.PathError,
        ) as problem:
            return None, f"project {project.name}: {problem}"
    if not configs:
        try:
            if host is None:
                return triagerelease.resolve_config(), None
            return triagerelease.resolve_config(host), None
        except (
            triagerelease.TriageReleaseError,
            settings.SettingsError,
            paths.PathError,
        ) as problem:
            return None, str(problem)
    found = set(configs.values())
    if len(found) != 1:
        return None, (
            "drive.triage_release settings disagree across driven projects "
            f"({', '.join(sorted(configs))}): set them once in the host "
            "config or give every driven project the same values"
        )
    return found.pop(), None


def _gate_all(
    items,
    registered,
    out,
    *,
    now,
    live_set,
    limits,
    quota_for,
    pool,
    ledger_data,
    read_labels,
    hold_label,
    released=None,
    finished=None,
    agent_roles=None,
    agent_states=None,
    agent_tickets=None,
    reviews=None,
    fix_threshold=None,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    index_for=None,
    pulls_max_calls=None,
    claims_by_key=None,
    review_by_key=None,
    driven,
    area_configs=None,
    area_errors=None,
    ready_labels=None,
    ready_errors=None,
    branch_green=None,
    hold_labels=None,
    hold_disagreements=None,
    held_worktrees=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    sync_failed_repos=None,
    budget_skipped_repos=None,
    operators=None,
):
    """Eligibility plus the section 3 gate order over every candidate.

    Returns (gated_rows, problems, requested, pulls_calls,
    pulls_limited, pulls_by_key, pull_errors): one `Gated` per
    candidate in section 3 order, one error line per project whose
    policy or quota settings failed, the set of (repo, number) any
    project requested this pass (which the stuck sweep reads for
    withdrawals), the GitHub calls the pulls lookup spent, whether it
    hit its cap, the linked-pull map the pass read (None when the
    pass listed nothing, so rows read empty), and the first error per
    unreadable ticket. The claiming pass rebuilds its in-pass area
    snapshot from the same two maps, so the gate and the re-check
    read the same pulls. The auto-merge step rebuilds the same rows
    from those two maps, so it costs no second lookup. A project with no
    eligibility entry prints its logbook line to `out`. `released`
    ({(repo, number): reviewer id} freed this pass) simulates the
    post-release rows, so a plan over still-claimed rows gates what
    the real pass would gate after the release; `finished` carries the
    newest finished entry per ticket for the reviewer and fix-round
    readiness; `agent_roles` ({agent id: role} for visible entries),
    resolved through `agent_states` and `agent_tickets` by ticket,
    feeds the gate's reviewer-holder skip, so a plan matches the
    claiming pass. `reviews` ({(repo, number): latest review record})
    feeds the gate's fix-round threshold; `fix_threshold` (None reads
    the `drive.fix_round_threshold` host setting) is the lowest finding
    severity that still opens a fix round; `index_for` (None builds
    rows with no pulls, which is what a pulls-less `--plan` does: with
    no pulls index it lists nothing) feeds the pass's one linked-pull
    map, which the eligibility rows and the gate rows share, so the
    policies and the gate read the same row pulls with no second
    lookup.
    `claims_by_key` ({(repo, number): claim start} from `claim_starts`,
    None reads every row as unclaimed) scopes the merged-pull check to
    merges newer than the claim start, and bounds the closed-pull
    listing to the older of the oldest live claim start and the
    horizon behind the pass (the horizon alone when nothing is
    claimed, never past the hard maximum), so every merge the scope
    could fire on is listed, except merges older than the hard maximum.
    `review_by_key` ({(repo, number): recorded in review}
    from `board_review_keys`, None reads every row as no recorded
    review) carries the board's stored Status verdict onto the rows,
    so a pulls-less plan (one with no pulls index, which lists
    nothing) still refuses a fresh start on a card the board shows
    in review.
    The dependency block resolves every stored
    `blocked_by` ref against the same rows the gate reads, so a
    blocked ticket skips with its blocker named and `--plan` shows
    why with no tracker contact. `pulls_max_calls` (None reads
    the `drive.pulls_max_calls` host setting) caps the listing calls
    for the pass. The map is built
    lazily: a pulls-less eligibility run first finds which tickets any
    project wants, then only the fetchable ones (open, unheld or
    managed-held, and in a repository the pass drives) plus every open
    managed-claimed row the pass drives (for the stale-claim recovery,
    so a dead claim no policy wants still lists its pulls) plus every
    open unclaimed needs-decision row the pass drives (for the clean
    review of stuck tickets, so a released stuck row no policy wants
    still lists its pulls) trigger one
    listing per repository; with none to check the tracker is never
    contacted. A pass that hits the cap
    prints "pulls lookup limited" and refuses the unchecked starts,
    failing closed like an unreadable listing. `driven` ({project
    name: tracker repos it drives}, through the one `driven_repos`
    resolver; required, and an empty mapping drives nothing) keeps
    each project on its own repositories: the policy sees only rows
    for repos the project drives, a request for any other repo is
    dropped, and rows no registered project drives never enter the
    held-row loop either, so a foreign row is never a candidate and
    never claimed. Each project with a dropped row prints how many
    foreign rows it ignored. Each resolving policy loads once per
    pass: the pulls-less pre-pass and the main loop share the loaded
    policies, so a policy's top-level code runs once per pass.
    With a non-empty `drive.area_prefix` a project's area options
    (prefix, merge hold, fail-open, limit and overrides) resolve
    through `area_configs_for` (threaded in as `area_configs`
    with its `area_errors` by a launching pass, which resolves once
    per pass; resolved here only when no map is threaded),
    same-project rows whose in-hand labels carry the prefix join the
    pulls fetch set (reusing the one listing per repository), the
    gate refuses starts past the area limit with code `area`, and
    higher-priority limit waiters drain lower-priority starts in
    overlapping areas, also with code `area`. A project with an
    `area_errors` entry refuses every start with code `area` naming
    the invalid configuration instead of gating past it, failing
    closed, and the message joins `problems`. With
    `eligibility.milestone_first` on for
    a project, that project's own candidates post-sort by milestone
    (earliest due date, then version title, unmilestoned and
    closed-milestone last) ahead of the priority rank, while rows for
    every other project keep today's order exactly; every gated row
    for the opted-in project names its milestone in the reason
    (`milestone none` for unmilestoned rows, and a bad-due note when
    the stored due date is outside ISO shape), so `--plan` shows it.
    `hold_disagreements` ({project name: its conflicting
    `board.hold_label` values}, resolved once per pass beside the
    labels) fails a project closed: the pre-pass spends no pulls
    lookups on its rows, and the main loop reports the conflict and
    skips the project, so no row is selected or gated under the
    shared fallback label. None reads as no disputes.
    `sync_failed_repos` (None gates every row, as the plan pass
    does: it syncs nothing) names the repos whose rows are
    unverified this pass: permits still gate so a fresh row can prove
    itself through the fail-closed claim path, but every skip verdict
    for such a row carries an unverified marker, so no skip reads as
    current for a row the pass refused to decide from.
    `budget_skipped_repos` (None reads every unverified repo as a
    genuinely failed sync) names the failed repos whose sync never ran
    because a budget ran out, so their skip markers name the spent
    budget instead of a failed sync.
    `operators` (tracker repos to maintainer logins, or one shared
    list) resolves per repo through the mirror helper, so the gate
    never routes a review onto an outside pull.
    Nothing is written.
    """
    if driven is None:
        driven = {}
    if fix_threshold is None:
        try:
            fix_threshold = settings.load(root=None)["drive.fix_round_threshold"]
        except settings.SettingsError as problem:
            problems = [f"korapy drive: {problem}"]
            fix_threshold = reviewrecord.DEFAULT_FIX_THRESHOLD
        else:
            problems = []
    else:
        problems = []
    if worker_resume_max is None or worker_resume_backoff_s is None:
        try:
            resolved_settings = settings.load(root=None)
        except settings.SettingsError:
            resolved_settings = None
        if worker_resume_max is None:
            worker_resume_max = worker_setting(
                resolved_settings, "drive.worker_resume_max", DEFAULT_WORKER_RESUME_MAX
            )
        if worker_resume_backoff_s is None:
            worker_resume_backoff_s = worker_setting(
                resolved_settings,
                "drive.worker_resume_backoff_s",
                DEFAULT_WORKER_RESUME_BACKOFF_S,
            )
    pull_errors: dict = {}
    pulls_by_key = None
    pulls_calls = 0
    pulls_limited = False
    union = _driven_union(driven)
    policies: dict = {}
    policy_errors: dict = {}
    for project in registered:
        if not project.eligibility:
            continue
        try:
            policies[project.name] = eligibility.load_policy(
                project.eligibility, project=project.name, base=project.root
            )
        except eligibility.EligibilityError as problem:
            policy_errors[project.name] = problem
    if area_configs is None:
        area_configs, area_errors = area_configs_for(registered)
    if area_errors is None:
        area_errors = {}
    for project in registered:
        message = area_errors.get(project.name)
        if message is not None:
            problems.append(f"korapy drive: {message}")
    if ready_labels is None:
        ready_labels, ready_errors = ready_labels_for(registered)
    if ready_errors is None:
        ready_errors = {}
    if hold_labels is None:
        hold_labels, resolved = hold_labels_for(registered)
        if hold_disagreements is None:
            hold_disagreements = resolved
    if hold_disagreements is None:
        hold_disagreements = {}
    hold_for = hold_labels.get
    milestone_projects = {name for name, on in milestone_first_for(registered).items() if on}
    if index_for is not None:
        wanted: dict = {}
        for project in registered:
            policy = policies.get(project.name)
            if policy is None:
                continue
            if project.name not in ready_labels:
                # Settings failed to load: the main loop reports the
                # quota problem and skips the project, so the pre-pass
                # skips it too instead of reading it as opted out and
                # spending pulls lookups its rows never use.
                continue
            if project.name in hold_disagreements:
                # Entries disagree on the hold label: the main loop
                # reports the conflict and skips the project, so the
                # pre-pass spends no pulls lookups on rows the pass
                # never uses.
                continue
            label = hold_for(project.name, hold_label)
            try:
                requests = policy.eligible(
                    eligibility.rows_from_items(items, review_by_key=review_by_key),
                    now=now,
                    ready=ready_labels[project.name],
                    hold_label=label,
                )
            except eligibility.EligibilityError:
                continue
            for request in requests:
                wanted.setdefault((request.repo, request.number), []).append(label)
        pre_by_key = _released_rows(
            items, released, claims_by_key=claims_by_key, review_by_key=review_by_key
        )
        fetch_keys = {
            key
            for key, labels in wanted.items()
            if key[0] in union
            and any(pulls_check_needed(pre_by_key.get(key), hold_label=label) for label in labels)
        }
        if any(prefix for prefix, _, _, _, _ in area_configs.values()):
            for project in registered:
                prefix = area_configs.get(project.name, ("", True, False, 1, {}))[0]
                if not prefix:
                    continue
                allowed = set(driven.get(project.name, ()))
                for key, area_row in pre_by_key.items():
                    if key[0] not in allowed:
                        continue
                    if area_row.state != "open" or area_row.external:
                        continue
                    if eligibility.area_paths(area_row.labels, prefix=prefix):
                        fetch_keys.add(key)
        if claims_by_key:
            for key, start in claims_by_key.items():
                if start is None or key[0] not in union:
                    continue
                stale_row = pre_by_key.get(key)
                if stale_row is None:
                    continue
                if stale_row.state != "open" or stale_row.external:
                    continue
                if not is_managed_agent(getattr(stale_row, "agent", "")):
                    continue
                fetch_keys.add(key)
        for key, stuck_row in pre_by_key.items():
            if key[0] not in union:
                continue
            if stuck_row.state != "open" or stuck_row.external:
                continue
            if getattr(stuck_row, "agent", ""):
                continue
            if iface.NEEDS_DECISION not in (getattr(stuck_row, "labels", None) or ()):
                continue
            fetch_keys.add(key)
        if fetch_keys:
            if pulls_max_calls is None:
                try:
                    pulls_max_calls = settings.load(root=None)["drive.pulls_max_calls"]
                except settings.SettingsError as problem:
                    problems.append(f"korapy drive: {problem}")
                    pulls_max_calls = DEFAULT_PULLS_MAX_CALLS
            pulls_by_key, pulls_calls, pulls_limited = linked_pulls_map(
                fetch_keys,
                index_for,
                max_calls=pulls_max_calls,
                errors=pull_errors,
                claims_by_key=claims_by_key,
                now=now,
            )
            if pulls_limited:
                unchecked = sum(1 for key in fetch_keys if pulls_by_key.get(key) is None)
                print(
                    f"pulls lookup limited at {pulls_max_calls} call(s): "
                    f"{unchecked} ticket(s) left unchecked, starts refused",
                    file=out,
                )
    by_key = _released_rows(
        items,
        released,
        pulls_by_key=pulls_by_key,
        pulls_errors=pull_errors,
        claims_by_key=claims_by_key,
        review_by_key=review_by_key,
    )
    waits = {(item.repo, item.number): item.tracker_updated_at for item in items}
    area_rows_by_project: dict = {}
    candidates = []
    for project in registered:
        allowed = set(driven.get(project.name, ()))
        ignored = {
            (item.repo, item.number)
            for item in items
            if item.repo not in allowed and item.state == "open"
        }
        if project.name not in quota_for:
            try:
                quota_for[project.name] = _project_quota(project, pool)
            except settings.SettingsError as problem:
                problems.append(f"korapy drive: {problem}")
                continue
        if project.name not in ready_labels:
            # Settings failed to load: a live pass reports the same
            # file through the quota read above and never reaches here,
            # so surface the already-captured failure for the
            # pre-seeded path instead of reading the project as opted
            # out and dispatching its unlabelled tickets. The error
            # comes from the one `ready_labels_for` snapshot, never a
            # second load, so the report always matches the gating
            # decision even when the file changed mid-pass.
            if project.name in ready_errors:
                problems.append(f"korapy drive: {ready_errors[project.name]}")
            else:
                problems.append(
                    f"korapy drive: project {project.name} is missing "
                    "from the ready labels, skipping its rows"
                )
            continue
        shown = [item for item in items if item.repo in allowed]
        if project.name in policy_errors:
            problems.append(f"korapy drive: {policy_errors[project.name]}")
            continue
        if project.name in hold_disagreements:
            values = ", ".join(repr(value) for value in hold_disagreements[project.name])
            problems.append(
                f"korapy drive: project {project.name}: conflicting board.hold_label "
                f"entries ({values}), skipping its rows until they agree"
            )
            continue
        policy = policies.get(project.name)
        if policy is None:
            print(
                f"project {project.name}: {eligibility.no_entry_line(project.name)}",
                file=out,
            )
            continue
        project_rows = eligibility.rows_from_items(
            shown,
            pulls_by_key=pulls_by_key,
            pulls_errors=pull_errors,
            review_by_key=review_by_key,
        )
        area_rows_by_project[project.name] = project_rows
        try:
            requests = policy.eligible(
                project_rows,
                now=now,
                ready=ready_labels[project.name],
                hold_label=hold_for(project.name, hold_label),
            )
        except eligibility.EligibilityError as problem:
            problems.append(f"korapy drive: {problem}")
            continue
        for requested in requests:
            key = (requested.repo, requested.number)
            if requested.repo not in allowed:
                if key in by_key:
                    ignored.add(key)
                continue
            candidates.append(
                GateInput(project.name, requested, by_key.get(key), waits.get(key, 0.0))
            )
        if ignored:
            count = len(ignored)
            print(
                f"project {project.name}: ignored {count} foreign row{'s' if count != 1 else ''}",
                file=out,
            )
    requested_keys = {
        (candidate.request.repo, candidate.request.number)
        for candidate in candidates
        if candidate.request is not None
    }
    for item in items:
        if item.state != "open" or not item.agent:
            continue
        if item.repo not in union:
            continue
        if (item.repo, item.number) in requested_keys:
            continue
        if released is not None and (item.repo, item.number) in released:
            continue
        key = (item.repo, item.number)
        candidates.append(GateInput("", None, by_key.get(key), waits.get(key, 0.0)))

    counted: dict = {}
    for entry_project, _, _ in live_set:
        counted[entry_project] = counted.get(entry_project, 0) + 1

    def floor_of(name):
        return admission.bounds(limits.projects.get(name))[0]

    blocked_states = {key: crow.state for key, crow in by_key.items()}
    stop_starts = False
    #: Resume, fix and review rows skipped only on capacity, oldest
    #: first: a later fresh start is refused while any of these waits,
    #: naming the first, so the refusal reads as waiting, not failure.
    waiting: list[str] = []
    gated_rows = []
    for candidate in order(candidates, milestone_first=milestone_projects):
        suffix = ""
        if candidate.project in milestone_projects and candidate.row is not None:
            suffix = milestone_suffix(candidate.row)
        if candidate.request is not None and candidate.row is not None:
            holder_now = candidate.row.agent
            effective_kind = route_kind(candidate.request.kind, holder_now)
            if (
                stop_starts
                and effective_kind in admission.FRESH_KINDS
                and counted.get(candidate.project, 0) >= floor_of(candidate.project)
            ):
                ref = f"{candidate.request.repo}#{candidate.request.number}"
                reason = f"{ref}: host full, new starts stop here{suffix}"
                if waiting:
                    reason += f"; {waiting[0]} waits on capacity, resumes and reviews first"
                gated_rows.append(
                    Gated(
                        project=candidate.project,
                        repo=candidate.request.repo,
                        number=candidate.request.number,
                        kind=effective_kind,
                        verdict="skip",
                        reason=reason,
                        code=admission.TOTAL_FULL,
                    )
                )
                continue
        if (area_errors or {}).get(candidate.project) is not None:
            holder_now = candidate.row.agent if candidate.row is not None else ""
            routed = (
                route_kind(candidate.request.kind, holder_now)
                if candidate.request is not None
                else ""
            )
            if routed == "start" and candidate.request is not None:
                ref = f"{candidate.request.repo}#{candidate.request.number}"
                gated_rows.append(
                    _skip(
                        candidate,
                        "start",
                        "area",
                        f"{ref}: area configuration invalid, start refused{suffix}",
                    )
                )
                continue
        area_prefix, area_hold_until_merged, area_fail_open, area_cap, area_caps = area_configs.get(
            candidate.project, ("", True, False, 1, {})
        )
        verdict = gate(
            candidate,
            read_labels=read_labels,
            hold_label=hold_for(candidate.project, hold_label),
            live=live_set,
            limits=limits,
            quota_source=quota_for.get(candidate.project, EMPTY_QUOTA),
            ledger=ledger_data,
            now=now,
            load_per_cpu=load_per_cpu,
            max_load_factor=max_load_factor,
            unknown_passes=unknown_passes,
            max_unknown_passes=max_unknown_passes,
            finished=finished,
            agent_roles=agent_roles,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            reviews=reviews,
            fix_threshold=fix_threshold,
            area_rows=area_rows_by_project.get(candidate.project, ()),
            area_prefix=area_prefix,
            area_hold_until_merged=area_hold_until_merged,
            area_fail_open=area_fail_open,
            area_cap=area_cap,
            area_caps=area_caps,
            claims_by_key=claims_by_key,
            live_keys={(repo, number) for _, repo, number in live_set or ()},
            blocked_states=blocked_states,
            branch_green=branch_green,
            held_worktrees=held_worktrees,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            operators=(
                mirror._ops_for(operators, candidate.row.repo)
                if candidate.row is not None
                else None
            ),
        )
        if suffix:
            verdict = replace(verdict, reason=verdict.reason + suffix)
        if verdict.verdict == "skip":
            repo = (
                candidate.request.repo
                if candidate.request is not None
                else (candidate.row.repo if candidate.row is not None else "")
            )
            if _repo_unverified(repo, sync_failed_repos):
                cause = _refusal_cause(repo, budget_skipped_repos)
                verdict = replace(verdict, reason=f"{verdict.reason}; {cause}, row unverified")
        if verdict.code in (admission.TOTAL_FULL, admission.RESERVE):
            stop_starts = True
        if (
            verdict.verdict == "skip"
            and verdict.kind in admission.WAITING_KINDS
            and verdict.code in (admission.TOTAL_FULL, admission.RESERVE)
        ):
            waiting.append(f"{verdict.repo}#{verdict.number}")
        elif verdict.verdict != "skip" and verdict.kind in admission.FRESH_KINDS and waiting:
            ref = f"{verdict.repo}#{verdict.number}"
            verdict = Gated(
                project=verdict.project,
                repo=verdict.repo,
                number=verdict.number,
                kind=verdict.kind,
                verdict="skip",
                reason=(
                    f"{ref}: fresh start refused: {waiting[0]} waits on capacity, "
                    "resumes and reviews first" + suffix
                ),
                code=admission.TOTAL_FULL,
            )
            stop_starts = True
        gated_rows.append(verdict)
    if any(entry.code == "area" and entry.kind == "start" for entry in gated_rows):
        _apply_priority_drain(
            gated_rows,
            by_key,
            area_rows_by_project,
            area_configs,
            milestone_projects,
            claims_by_key=claims_by_key,
            live_keys={(repo, number) for _, repo, number in live_set or ()},
        )
    return (
        gated_rows,
        problems,
        set(requested_keys),
        pulls_calls,
        pulls_limited,
        pulls_by_key,
        pull_errors,
    )


def _apply_priority_drain(
    gated_rows,
    by_key,
    area_rows_by_project,
    area_configs,
    milestone_projects,
    claims_by_key=None,
    live_keys=None,
) -> None:
    """Drain lower-priority starts behind higher-priority area waiters. Pure edits.

    Waiters are the starts this pass refused on their area limit,
    collected once per project through `area_waiters` (contended
    areas only, so a waiter in a roomy second area never drains it);
    every other start they outrank in an overlapping area drains
    behind them instead of starting, and a refused start a higher
    waiter outranks is renamed to the drain reason. The waiter's own
    limit reason stands: nothing stops, and holders already running
    finish. `by_key` maps `(repo, number)` to the pass rows;
    `gated_rows` is edited in place in section 3 order.
    """
    waiters: dict = {}
    projects = []
    for entry in gated_rows or ():
        if (
            entry.verdict == "skip"
            and entry.kind == "start"
            and entry.code == "area"
            and entry.project not in projects
        ):
            projects.append(entry.project)
    for project in projects:
        config = (area_configs or {}).get(project, ("", True, False, 1, {}))
        prefix, hold_until_merged, fail_open, cap, caps = config
        if not prefix:
            continue
        holders = (area_rows_by_project or {}).get(project, ())
        found = area_waiters(
            project,
            gated_rows,
            by_key,
            holders,
            prefix=prefix,
            hold_until_merged=hold_until_merged,
            fail_open=fail_open,
            area_cap=cap,
            area_caps=caps,
            claims_by_key=claims_by_key,
            live_keys=live_keys,
        )
        if found:
            waiters[project] = found
    if not waiters:
        return
    for index, entry in enumerate(gated_rows):
        project_waiters = waiters.get(entry.project)
        if not project_waiters or entry.kind != "start":
            continue
        if entry.verdict == "skip" and entry.code != "area":
            continue
        config = (area_configs or {}).get(entry.project, ("", True, False, 1, {}))
        if not config[0]:
            continue
        row = (by_key or {}).get((entry.repo, entry.number))
        if row is None:
            continue
        refusal = drain_refusal(row, project_waiters, prefix=config[0])
        if refusal is None:
            continue
        if entry.project in (milestone_projects or ()):
            refusal += milestone_suffix(row)
        if entry.verdict == "skip":
            gated_rows[index] = replace(entry, reason=refusal, code="area")
        else:
            gated_rows[index] = replace(
                entry, kind=entry.kind, verdict="skip", reason=refusal, code="area"
            )


def plan_rows(
    store,
    out,
    err,
    *,
    label,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    agent_states=None,
    finished_for=None,
    agent_roles=None,
    agent_tickets=None,
    live_units=None,
    repo_map=None,
    review_reader=None,
    driven,
    branch_green=None,
    forge=None,
    branch_green_cache=None,
    held_worktrees=None,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    index_for=None,
    pulls_max_calls=None,
    operators=None,
):
    """The read-only plan's candidate table, without printing it.

    The same join and gate `_pass` prints: `(table, problems,
    pulls_calls, pulls_limited, branch_calls, branch_map, None)`, or
    `(None, [], 0, False, 0, None, fatal)` when the pass cannot
    proceed. `index_for` feeds the pass's one linked-pull map, shared
    with the claiming pass through `pulls_index_for`, so the plan
    applies the same open-pull check instead of deciding on less;
    with none every row reads empty pulls and the summary counts zero
    pulls calls. `pulls_max_calls` caps the listing calls the same
    way. `operators` names the maintainers per repo, as in the
    claiming pass. `branch_map` is the effective default-branch gate map
    (the input `branch_green`, or the map the pass just read), so
    `_pass` can print the summary's one reading line. `out` carries the
    missing-record log lines callers discard or keep; the table
    itself is returned, so `korapy why` can pick one ticket's row
    while the pass prints the whole table. `branch_green`
    (`{repo: True | False | None | BRANCH_UNKNOWN | BRANCH_RUNNING}`,
    None disables the check), `forge` (None reads nothing) and
    `branch_green_cache` (the within-pass verdict cache) feed the
    default-branch gate: one gate read per repository with rows,
    counted in the returned `branch_calls`. Repos with no signal at
    all are named on `err` as `no signal on the default branch`, and
    repos still running as `default branch checks still running`,
    each once per repository (never once per ticket).
    """
    ctx, fatal = _read_inputs(
        store,
        out,
        err,
        now=now,
        projects_fn=projects_fn,
        live=live,
        limits=limits,
        quotas=quotas,
        ledger=ledger,
        read_labels=read_labels,
        hold_label=hold_label,
        pool=pool,
        repo_map=repo_map,
    )
    if fatal is not None:
        return None, [], 0, False, 0, None, fatal
    (
        items,
        registered,
        live_set,
        limits,
        hold_label,
        read_labels,
        ledger_data,
        quota_for,
        pool,
    ) = ctx
    plan_live = frozenset(live_units or ())
    authors = _capture_finished_holders(
        store, agent_states=agent_states, agent_tickets=agent_tickets, err=err
    )
    finished = resolve_finished(
        finished_for, authors, agent_states=agent_states, agent_tickets=agent_tickets
    )
    union = _driven_union(driven)
    reviews = (
        review_records_for(
            [item for item in items if item.repo in union],
            read=review_reader,
            err=err,
        )
        if review_reader is not None
        else None
    )
    released = reviewed_claims(authors, finished, live_units=plan_live)
    try:
        review_by_key = board_review_keys(store, items)
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy drive: cannot read Status records: {problem}", file=err)
        return None, [], 0, False, 0, None, USAGE
    try:
        plan_claims = claim_starts(store, items)
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy drive: cannot read claims: {problem}", file=err)
        return None, [], 0, False, 0, None, USAGE
    branch_calls = 0
    if branch_green is None and forge is not None:
        branch_green, branch_calls = branch_green_map(
            _branch_green_repos(items, union), forge, cache=branch_green_cache
        )
        for unknown in branch_unknown_repos(branch_green):
            print(f"korapy drive: {unknown}: no signal on the default branch", file=err)
        for running in branch_running_repos(branch_green):
            print(f"korapy drive: {running}: default branch checks still running", file=err)
    hold_labels, hold_disagreements = hold_labels_for(registered)
    gated_rows, problems, _, pulls_calls, pulls_limited, _, _ = _gate_all(
        items,
        registered,
        out,
        now=now,
        live_set=live_set,
        limits=limits,
        quota_for=quota_for,
        pool=pool,
        ledger_data=ledger_data,
        read_labels=read_labels,
        hold_label=hold_label,
        hold_labels=hold_labels,
        hold_disagreements=hold_disagreements,
        released=released,
        finished=finished,
        agent_roles=agent_roles,
        agent_states=agent_states,
        agent_tickets=agent_tickets,
        reviews=reviews,
        review_by_key=review_by_key,
        claims_by_key=plan_claims,
        driven=driven,
        branch_green=branch_green,
        held_worktrees=held_worktrees,
        load_per_cpu=load_per_cpu,
        max_load_factor=max_load_factor,
        unknown_passes=unknown_passes,
        max_unknown_passes=max_unknown_passes,
        worker_resumes=worker_resumes,
        worker_resume_max=worker_resume_max,
        worker_resume_backoff_s=worker_resume_backoff_s,
        index_for=index_for,
        pulls_max_calls=pulls_max_calls,
        operators=operators,
    )
    log_missing_reviews(out, finished, reviews, _released_rows(items, released), driven=driven)
    table = [
        Candidate(
            project=gated.project,
            repo=gated.repo,
            number=gated.number,
            kind=gated.kind,
            verdict=gated.verdict,
            reason=gated.reason,
        )
        for gated in gated_rows
    ]
    return table, problems, pulls_calls, pulls_limited, branch_calls, branch_green, None


def _pass(
    store,
    out,
    err,
    *,
    label,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    agent_states=None,
    finished_for=None,
    agent_roles=None,
    agent_tickets=None,
    live_units=None,
    repo_map=None,
    review_reader=None,
    driven,
    branch_green=None,
    forge=None,
    branch_green_cache=None,
    as_json=False,
    held_worktrees=None,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    project_order=None,
    read_starvation_path=None,
    backfill_config=None,
    backfill_day_path=None,
    backfill_today=None,
    triage_release_config=None,
    triage_release_day_path=None,
    triage_release_today=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    index_for=None,
    pulls_max_calls=None,
    operators=None,
) -> int:
    """One read-only pass: join eligibility to store rows, gate, print.

    Nothing is synced, claimed, enqueued, started, mirrored or journaled.
    A project whose policy or quota settings fail is skipped with one
    error line; the pass still gates every other project and exits 4.
    `agent_states`, `agent_tickets`, `finished_for` and `agent_roles`
    feed the reviewer and fix-round readiness exactly like the claiming
    pass, so the plan shows the verdicts the real pass would print;
    all are reads only. `live_units` filters the finished-reviewer
    simulation the same way the claiming pass filters its release, so
    a live unit's row gates as still claimed here too; without it every
    finished reviewer row simulates as released. The production CLI
    supplies the host units. `repo_map` is the pass's one
    per-project short-to-tracker map, threaded to the admission live set.
    `review_reader` feeds the gate's fix-round threshold from the
    session dirs (reads only, like the registry); with none the
    threshold sees no records, exactly as before. Only rows in a
    repository the pass drives are read, so a foreign row never
    reaches the lookup and prints no error line. Both passes also
    log each unheld finished reviewer (outcome `ok`) with no record
    once, naming the ticket and the reviewer, before the table, so a
    kept claim never logs a line the gate did not skip on. `index_for`
    (None reads every row with empty pulls and counts zero pulls
    calls) feeds the pass's one linked-pull map, shared with the
    claiming pass through `pulls_index_for`, so the plan applies the
    same open-pull check; listing is read-only, and the pass still
    syncs, claims, launches and mirrors nothing. `pulls_max_calls`
    caps the listing calls the same way, and `operators` names the
    maintainers per repo for the gate. `driven` ({project name:
    tracker repos it drives}, through the one
    `driven_repos` resolver; required, and an empty mapping drives
    nothing) keeps each project on its own repositories, and each
    project with a dropped row prints how many foreign rows it
    ignored. `as_json` prints the JSON document instead of the table.
    `branch_green`, `forge` and `branch_green_cache` feed the
    default-branch gate like `plan_rows` (one gate read per
    repository with rows, counted in the summary as `branch-green
    calls` and in the JSON document as `branch_calls`); the pass
    prints plan_rows' effective gate map as the summary's one
    `default branch:` reading line.
    `project_order` (None prints no order line) is the stated project
    sequence the plan shows, boosted by the projects the
    `read_starvation_path` record names as starved last pass; the plan
    reads that record only, never writes it. `backfill_config` (None
    prints no preview) is the backfill setup the preview decides
    through, with `backfill_day_path` and `backfill_today` feeding
    its daily count read (both None read zero, so tests pin the
    count without touching the host); the preview prints what the
    next pass would release plus the summary line, and `--plan
    --json` carries the same preview as the document's `backfill`
    key, all without releasing anything. `triage_release_config`
    (None prints no preview) is the needs-triage self-release setup
    the preview decides through, with `triage_release_day_path` and
    `triage_release_today` feeding its daily count read the same
    way; its preview prints what the next pass would release plus
    its own summary line, all without releasing anything.
    """
    table, problems, pulls_calls, pulls_limited, branch_calls, branch_map, fatal = plan_rows(
        store,
        out,
        err,
        label=label,
        now=now,
        projects_fn=projects_fn,
        live=live,
        limits=limits,
        quotas=quotas,
        ledger=ledger,
        read_labels=read_labels,
        hold_label=hold_label,
        pool=pool,
        agent_states=agent_states,
        finished_for=finished_for,
        agent_roles=agent_roles,
        agent_tickets=agent_tickets,
        live_units=live_units,
        repo_map=repo_map,
        review_reader=review_reader,
        driven=driven,
        branch_green=branch_green,
        forge=forge,
        branch_green_cache=branch_green_cache,
        held_worktrees=held_worktrees,
        load_per_cpu=load_per_cpu,
        max_load_factor=max_load_factor,
        unknown_passes=unknown_passes,
        max_unknown_passes=max_unknown_passes,
        worker_resumes=worker_resumes,
        worker_resume_max=worker_resume_max,
        worker_resume_backoff_s=worker_resume_backoff_s,
        index_for=index_for,
        pulls_max_calls=pulls_max_calls,
        operators=operators,
    )
    if fatal is not None:
        return fatal
    if project_order is not None:
        starred = (
            _starved_first_names(read_starvation_path) if read_starvation_path is not None else []
        )
        shown = ordered_projects(list(project_order), starved_first=starred)
        if shown:
            print(f"korapy drive: sync order: {', '.join(shown)}", file=err)
    preview_lines: list = []
    preview_doc = None
    if backfill_config is not None:
        previewed = plan_backfill_preview(
            store=store,
            out=out,
            err=err,
            now=now,
            gated=table,
            projects_fn=projects_fn,
            live=live,
            limits=limits,
            quotas=quotas,
            ledger=ledger,
            read_labels=read_labels,
            hold_label=hold_label,
            pool=pool,
            repo_map=repo_map,
            driven=driven,
            branch_green=branch_map,
            config=backfill_config,
            day_path=backfill_day_path,
            today=backfill_today,
        )
        if previewed is not None:
            preview_lines, preview_doc = previewed
    if triage_release_config is not None:
        triage_previewed = plan_triage_release_preview(
            store=store,
            out=out,
            err=err,
            now=now,
            projects_fn=projects_fn,
            live=live,
            limits=limits,
            quotas=quotas,
            ledger=ledger,
            read_labels=read_labels,
            hold_label=hold_label,
            pool=pool,
            repo_map=repo_map,
            driven=driven,
            index_for=index_for,
            pulls_max_calls=pulls_max_calls,
            pulls_calls=pulls_calls,
            claims_by_key=None,
            config=triage_release_config,
            day_path=triage_release_day_path,
            today=triage_release_today,
        )
        if triage_previewed is not None:
            triage_lines, triage_doc = triage_previewed
            preview_lines.extend(triage_lines)
        else:
            triage_doc = None
    else:
        triage_doc = None
    if as_json:
        out.write(
            render_json(
                table,
                label=label,
                pulls_calls=pulls_calls,
                pulls_limited=pulls_limited,
                branch_calls=branch_calls,
                backfill=preview_doc,
                triage_release=triage_doc,
            )
        )
    else:
        out.write(
            render(
                table,
                label=label,
                pulls_calls=pulls_calls,
                pulls_limited=pulls_limited,
                branch_calls=branch_calls,
                branch_green=branch_map,
            )
        )
        for line in preview_lines:
            out.write(line + "\n")
    for problem in problems:
        print(problem, file=err)
    return USAGE if problems else OK


def production_operators(registered, git, *, resolved=None):
    """`{tracker_repo: operators}` across every registered project's root.

    Resolves through the shared helper, the same way sync and mirror
    do, so the pass's sync, freshness re-reads and mirror agree with
    both CLIs on which authors are internal. `resolved` maps each
    registered root to its already-resolved `{name: (tracker repo,
    operators)}` entries: with it the pass shares its one resolution
    instead of resolving again (every root in `registered` must have
    an entry; a root with no entry is `(None, problem)` naming it,
    never a bare KeyError; with none, the builder resolves its own.
    Returns
    (mapping, None), or (None, problem) on the first configuration
    error: a root that does not resolve, or two projects mapping one
    tracker repo with different operator lists (judged through the
    shared `syncli.operator_disagreement`, the same judge the doctor
    report reads). A shared tracker repo with the same operators
    everywhere keeps the first list; a disagreement across projects
    names both projects and the repo, while two entries inside one
    project name both entry names, so the second registration never
    silently loses.
    """
    mapping = {}
    claims = []
    for project in registered:
        if resolved is None:
            try:
                names = settings.repo_names(project.root)
            except settings.SettingsError as err:
                return None, str(err)
            entries, problem = syncli.repo_operators(project.root, names, git)
            if problem is not None:
                return None, problem
        else:
            try:
                entries = resolved_entries(resolved, project.root)
            except settings.SettingsError as err:
                return None, str(err)
        for name, (tracker_repo, ops) in entries.items():
            claims.append((project.name, name, tracker_repo, ops))
            if tracker_repo not in mapping:
                mapping[tracker_repo] = ops
    problem = syncli.operator_disagreement(claims)
    if problem is not None:
        return None, problem
    return mapping, None


def production_pull_index(registered, resolved, *, git=None, store=None):
    """`(index_for, None)` over the pass's trackers, or `(None, problem)`.

    The plan's read-only pulls listing through the same per-repo
    trackers as the claiming pass, so the plan gates on the same
    open-pull check instead of deciding on less. `resolved` maps each
    registered root to its already-resolved entries (every root in
    `registered` must have one); `git` is the local git seam (None
    reads the host default) and `store` backs the etag map the
    listing revalidates against (None keeps one pass-local memory
    map). A root that does not resolve is the problem string naming
    it. Building the trackers reads no tracker: the listing itself
    happens later in the pass, read-only.
    """
    run = syncli.git if git is None else git
    by_repo: dict = {}
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError as err:
            return None, str(err)
        try:
            root_entries = resolved_entries(resolved, project.root)
        except settings.SettingsError:
            return None, f"project {project.name} has no resolved entries"
        mapping, problem = trackers.production_trackers(
            project.root,
            list(root_entries),
            git=run,
            entries=root_entries,
            etags=store,
        )
        if problem is not None:
            return None, problem
        for entry in mapping.values():
            by_repo.setdefault(entry.tracker_repo, entry.tracker)

    def plan_tracker_factory(repo, _by_repo=by_repo):
        return _by_repo[repo]

    return pulls_index_for(plan_tracker_factory), None


def production_plan_inputs(*, now, git=None):
    """The read-only plan's host inputs, shared by `drive --plan` and `why`.

    `(inputs, note, None)` on success, `(None, None, message)` when the
    pass cannot proceed. `inputs` carries `registered`, `resolved`,
    `repo_map`, `agent_states`, `agent_tickets`, `finished_for`,
    `agent_roles`, `review_reader`, `live_units`, `held_worktrees`,
    `driven`, `worker_resumes` (the resume state pruned against the
    finished entries) and `operators` (maintainer logins per tracker
    repo): the same assembly the plan branch ran inline, so
    the table and the per-ticket answer gate the same rows. `note` names a
    degraded live-units or worktree-holders read the caller reports
    without failing (the plan treats finished rows as released and
    held worktrees as fresh starts); `git` is the local git seam
    (None reads the host default). Reads only: no sync, no lock, no
    tracker contact.
    """
    run = syncli.git if git is None else git
    try:
        registered = projects.load_all()
    except projects.ProjectsError as problem:
        return None, None, str(problem)
    resolved = {}
    for project in registered:
        try:
            names = settings.repo_names(project.root)
        except settings.SettingsError as err:
            return None, None, str(err)
        entries, problem = syncli.repo_operators(project.root, names, run)
        if problem is not None:
            return None, None, problem
        resolved[project.root] = entries
    operators, problem = production_operators(registered, run, resolved=resolved)
    if problem is not None:
        return None, None, problem
    problem = shared_hold_label_problem(registered, run, resolved=resolved)
    if problem is not None:
        return None, None, problem
    try:
        repo_map = production_repo_maps(registered, resolved=resolved)
        agent_states, _, agent_tickets = production_stuck_inputs(
            registered, now=now, mapping=repo_map
        )
        finished_for = production_finished_for(registered, now=now, mapping=repo_map)
        agent_roles = production_agent_roles(now=now)
        review_reader = production_review_reader(registered, git=run, mapping=repo_map)
        driven = {project.name: driven_repos(project, resolved=resolved) for project in registered}
    except settings.SettingsError as problem:
        return None, None, str(problem)
    try:
        live_units, outage = degraded_live_units(
            registered, now=now, mapping=repo_map, read_orphans=production_orphan_inputs
        )
    except settings.SettingsError as problem:
        return None, None, str(problem)
    live_note = None
    if outage is not None:
        live_note = f"cannot read live units, plan treats finished rows as released ({outage})"
        held_worktrees = {}
        held_note = None
    else:
        try:
            held_worktrees = foreign_worktree_holders(registered, driven, live_units)
        except units.Unreachable as problem:
            held_worktrees = {}
            held_note = (
                f"cannot read worktree holders, held worktrees show as fresh starts ({problem})"
            )
        else:
            held_note = None
    note = "; ".join(part for part in (live_note, held_note) if part) or None
    try:
        worker_resumes = prune_worker_resumes(
            load_worker_resumes(worker_resume_path()), finished_for
        )
    except paths.PathError:
        worker_resumes = {}
    return (
        {
            "registered": registered,
            "resolved": resolved,
            "repo_map": repo_map,
            "agent_states": agent_states,
            "agent_tickets": agent_tickets,
            "finished_for": finished_for,
            "agent_roles": agent_roles,
            "review_reader": review_reader,
            "live_units": live_units,
            "held_worktrees": held_worktrees,
            "driven": driven,
            "worker_resumes": worker_resumes,
            "operators": operators,
        },
        note,
        None,
    )


def _without_share_spent(lines, slice_budget) -> tuple:
    """`(kept, spent)` splitting a spent share from genuine failures. Pure.

    Lines carrying a share marker read as share starvation, not
    failure: the pass collapses them into its one line per project
    instead of failing the repo. The slice marker only counts once
    the slice is exhausted; the bucket marker counts whenever a
    slice watches the repo, since the shared bucket can sit at its
    reserve while the slice still holds calls. Anything else (or any
    line when no slice watches this repo) stays a genuine failure.
    """
    if slice_budget is None:
        return list(lines), False
    exhausted = bool(slice_budget.exhausted)
    kept = []
    spent = False
    for line in lines:
        if LOOP_SHARE_MARKER in line:
            spent = True
        elif SHARE_SPENT_MARKER in line and exhausted:
            spent = True
        else:
            kept.append(line)
    return kept, spent


def _note_starved(starved, project, count=1) -> None:
    """Count `count` share-starved repos for `project`, when recorded."""
    if starved is None or not project:
        return
    starved[project] = starved.get(project, 0) + count


class _SummedBudget(NamedTuple):
    """The pass's summed read spend, cap and exhaustion over every slice."""

    spent: int
    max_calls: int
    exhausted: bool


def _summed_budget(project_budgets) -> _SummedBudget:
    """One budget's spend, cap and exhaustion over every project slice. Pure."""
    budgets = list((project_budgets or {}).values())
    return _SummedBudget(
        spent=sum(budget.spent for budget in budgets),
        max_calls=sum(budget.max_calls for budget in budgets),
        exhausted=any(budget.exhausted for budget in budgets),
    )


def _pass_budget_spent(rest_budget, project_budgets) -> bool:
    """Whether the pass spent its REST budget, whole or sliced. Pure.

    A fully-skipped pass (nothing synced) then exits 1 like the pulls
    cap, instead of reading as a healthy pass: the `rest budget
    spent` stderr line names the carry-over, and the exit names the
    stall. A mid-pass spend that still synced rows stays a success.
    """
    if rest_budget is not None and bool(rest_budget.exhausted):
        return True
    if project_budgets is not None and bool(_summed_budget(project_budgets).exhausted):
        return True
    return False


def _note_pacer_hit(pacer_starved, repo) -> None:
    """Record one repo the shared bucket refused, when recorded."""
    if pacer_starved is not None and repo not in pacer_starved:
        pacer_starved.append(repo)


def sync_all(
    store,
    tracker_factory,
    *,
    operators,
    now,
    pulls_max_calls=None,
    live=None,
    hold_labels=None,
    hold_label=hold.HOLD_LABEL,
    audit_per_pass=None,
    rest_budget=None,
    driven=None,
    project_order=None,
    project_budgets=None,
    starved=None,
    pacer_starved=None,
    budget_skipped=None,
):
    """Sync every repo with cached rows, each through its own tracker.

    ``tracker_factory`` maps a tracker repo to its tracker (labels or
    board, built by the one factory); board repos run the feed step then
    the board step, and a complete board poll also adopts the tracker's
    missing issues onto the board through the same reader, while every
    poll also syncs the Status column from the derived state. After a
    clean feed step every repo also runs the rolling audit over the
    least-recently-verified rows, so an item the offset-paged feed
    skipped heals without a manual audit run. Linked pulls
    for the Status step resolve once per repo through each
    reader's ``pulls_index`` seam, capped by ``pulls_max_calls`` (None
    reads the ``drive.pulls_max_calls`` host setting, the same budget
    the gate's linked-pull map spends); ``live`` holds the
    ``(repo, number)`` keys with a live agent, or None when liveness
    is unknown: the board step derives Claimed only for live claims
    (unknown reads every claim as live), so a stale Claimed card
    falls back to In review or Available. ``hold_labels`` maps project
    names to their ``board.hold_label`` (``hold_label`` the default):
    the board step derives Status on each repo's own hold, so a held
    card is never Claimed whatever the project names its label.
    ``audit_per_pass`` caps the
    rolling audit's re-reads per repo (None reads the
    ``sync.audit_per_pass`` host setting, 0 or less disables the
    audit; a broken host setting fails the pass as a configuration
    error by design, named in the store line (see
    `sync.rolling_audit_limit`). ``rest_budget``
    (None spends uncapped) stops the walk
    between repos once the pass spent its ``drive.rest_max_calls``
    budget: skipped repos keep their rows and their cursors, so the
    rest carries to the next pass. A budget-skipped repo counts as
    failed, so the scans refuse its kept rows that pass instead of
    deciding from them, and it is recorded in ``budget_skipped`` so
    the refusal lines name the spent budget instead of a failed sync.
    ``driven`` (None walks every repo
    with cached rows in name order, exactly as before) switches the
    walk to project mode: ``{project name: tracker repos it drives}``
    through the one ``driven_repos`` resolver, visited project by
    project in ``project_order`` (None reads name order, the
    registration order) with repos sorted inside each project.
    ``project_budgets`` (None leaves every project uncapped) is
    ``{project name: RestBudget}`` slicing the pass allowance between
    projects: a project whose slice is spent marks its remaining
    repos failed without an error line (their sync never ran, so their
    rows are unverified like a rest-budget skip), and a repo that
    spends the slice mid-sync collapses its spent lines instead of
    failing, so one project's exhaustion never fails the pass or the
    other projects. A repo the shared
    bucket refuses (the loop-share refusal) collapses the same way
    even with slice calls left, and both refusals record the project
    as starved. ``starved`` (None records nothing) gathers
    ``{project name: repos carried}`` for the pass summary and the
    read-starvation record. ``pacer_starved`` (None records nothing)
    gathers the repos the shared bucket itself refused this pass, so
    the caller can fold the machine-wide pacer stall into its own
    record beside the per-project shares. ``budget_skipped`` (None
    records nothing) gathers the repos whose sync never ran because
    the REST budget or a project slice ran out, so the refusal lines
    name the spent budget instead of a failed sync. Returns
    (seen, errors, store_errors, refused, adopt_errors, status_errors,
    adopted, written, audit_errors): the rows the feed and board steps
    applied (audit re-reads never count, so an idle pass over a seeded
    store still reads as nothing synced), one line per tracker/outage
    failure, one line per corrupt stored row, one line per refused read
    (a validation rejection the tracker answered, toward exit 1, never
    3), one line per failed board add and one per failed Status write
    (both retried next pass, never counted toward an exit), the
    ``repo#N`` names the adopt step added, the ``repo#N`` names the
    Status step set, and the rolling audit's failure lines (tracker,
    store and refused kinds alike, printed but never counted toward an
    exit, like adopt and status errors). The tenth element names the
    repos whose feed or board step failed with a tracker outage, whose
    feed or board read was refused, that have no tracker at all, that
    the spent REST budget skipped, or whose project slice ran out
    before their turn: a
    failed repo keeps its rows and its
    cursor (that
    is `sync_repo`'s contract) and the pass moves on to the next repo,
    so those rows are unverified this pass: the release and stuck
    steps refuse them instead of deciding from them, and the gate
    marks their skips unverified instead of printing them as
    current. A refused read
    still exits 1, never 3: the tracker answered. But a refused feed
    or board read verifies nothing, so its repo counts as failed; a
    listing that rejects every pass would otherwise age rows without
    bound. Post-read refuseds (adopt or Status lines after fresh
    upserts) stay verified: the poll proved the rows current. A repo
    the factory does not know is an error line, never
    a silent skip. With no factory there is nothing to sync from: no
    rows move and no errors are reported.

    The repo list itself parses no row JSON (`Store.repos`), so one
    corrupt row cannot hide the healthy repos; each repo's rows are then
    enumerated inside the pass, and a repo whose rows cannot be parsed
    is reported as one store line and skipped while the other repos
    still sync. The other stored enumerations in the drive pass need no
    guard here: orphan release, reviewed-claim release and stuck
    handling are already caught at their call sites, and the shared
    read setup aborts earlier with exit 4 on a corrupt row anyway.
    """
    if tracker_factory is None:
        return 0, [], [], [], [], [], (), (), (), ()
    seen = 0
    errors = []
    store_errors = []
    refused = []
    adopt_errors: list = []
    status_errors: list = []
    adopted: list = []
    written: list = []
    audit_errors: list = []
    failed: set = set()
    try:
        repos = store.repos()
    except (board.StoreError, sqlite3.Error) as err:
        return 0, [], [f"store repo listing unreadable: {err}"], [], [], [], (), (), (), ()
    if audit_per_pass is None:
        try:
            audit_per_pass = sync.rolling_audit_limit()
        except settings.SettingsError as err:
            # The host setting is unreadable, so no repo can audit:
            # report it as the pass's store line (exit 4 with nothing
            # synced) instead of raising past the caller. Falling back
            # to the default here could not keep the pass alive: one
            # broken value fails every settings load (see
            # `sync.rolling_audit_limit`), so the pass fails fast with
            # the setting named instead of degrading silently.
            return 0, [], [str(err)], [], [], [], (), (), (), ()
    if driven is None:
        targets = [(None, repo) for repo in sorted(repos)]
    else:
        targets = _sync_targets(repos, driven, project_order)
    outstanding: dict = {}
    for project, _repo in targets:
        outstanding[project] = outstanding.get(project, 0) + 1
    skipped: set = set()
    unrun = budget_skipped if budget_skipped is not None else set()
    for index, (project, repo) in enumerate(targets):
        if rest_budget is not None and rest_budget.exhausted:
            unrun_here = [other for _, other in targets[index:]]
            failed.update(unrun_here)
            unrun.update(unrun_here)
            break
        slice_budget = (project_budgets or {}).get(project)
        if project in skipped:
            outstanding[project] -= 1
            continue
        if slice_budget is not None and slice_budget.exhausted:
            skipped.add(project)
            _note_starved(starved, project, outstanding[project])
            outstanding[project] = 0
            unrun_here = [other for proj, other in targets[index:] if proj == project]
            failed.update(unrun_here)
            unrun.update(unrun_here)
            continue
        outstanding[project] -= 1
        try:
            tracker = tracker_factory(repo)
        except KeyError:
            errors.append(f"{repo}: no tracker for this repo, skipped")
            failed.add(repo)
            continue
        try:
            store.items(repo=repo)
        except board.StoreError as err:
            store_errors.append(str(err))
            continue
        ops = list(mirror._ops_for(operators, repo))
        result = sync.sync_repo(
            store,
            tracker,
            repo,
            operators=ops,
            now=now,
            cursor=store.get_cursor(repo, sync.CURSOR_NAME),
        )
        seen += result.items_seen
        fed_errors, fed_spent = _without_share_spent(result.errors, slice_budget)
        errors.extend(fed_errors)
        refused.extend(result.refused)
        store_errors.extend(result.store_errors)
        if any(LOOP_SHARE_MARKER in line for line in result.errors):
            # The bucket refused this repo even when its own slice
            # holds calls: a machine-wide pacer stall, recorded for
            # the pacer-starvation row beside the per-project share.
            _note_pacer_hit(pacer_starved, repo)
        if fed_spent:
            _note_starved(starved, project)
        if fed_errors or result.read_refused:
            failed.add(repo)
        if (
            not fed_errors
            and not result.refused
            and not result.store_errors
            and not (slice_budget is not None and slice_budget.exhausted)
        ):
            rolling = sync.audit_repo(
                store,
                tracker,
                repo,
                operators=ops,
                now=now,
                limit=audit_per_pass,
            )
            audit_kept, audit_spent = _without_share_spent(rolling.errors, slice_budget)
            audit_errors.extend(audit_kept)
            audit_errors.extend(rolling.refused)
            audit_errors.extend(rolling.store_errors)
            if audit_spent:
                _note_starved(starved, project)
        if not trackers.is_board_tracker(tracker):
            continue
        try:
            schema = sync.cached_board_schema(store, tracker, repo, now=now)
        except iface.TrackerRejected as err:
            refused.append(f"{repo}: {err}")
            continue
        except settings.SettingsError as err:
            store_errors.append(f"{repo}: {err}")
            continue
        except iface.TrackerError as err:
            schema_kept, schema_spent = _without_share_spent([f"{repo}: {err}"], slice_budget)
            errors.extend(schema_kept)
            if LOOP_SHARE_MARKER in str(err):
                _note_pacer_hit(pacer_starved, repo)
            if schema_spent:
                _note_starved(starved, project)
            if schema_kept:
                failed.add(repo)
            continue
        board_result = sync.sync_board_repo(
            store,
            tracker,
            schema,
            repo,
            operators=ops,
            now=now,
            max_pages=tracker.board_poll_pages,
            pulls_max_calls=pulls_max_calls,
            live=live,
            hold_label=(hold_labels or {}).get(project, hold_label),
        )
        seen += board_result.items_seen
        board_kept, board_spent = _without_share_spent(board_result.errors, slice_budget)
        if any(LOOP_SHARE_MARKER in line for line in board_result.errors):
            _note_pacer_hit(pacer_starved, repo)
        errors.extend(board_kept)
        refused.extend(board_result.refused)
        store_errors.extend(board_result.store_errors)
        adopt_kept, adopt_spent = _without_share_spent(board_result.adopt_errors, slice_budget)
        adopt_errors.extend(adopt_kept)
        status_kept, status_spent = _without_share_spent(board_result.status_errors, slice_budget)
        status_errors.extend(status_kept)
        adopted.extend(board_result.adopted)
        written.extend(board_result.status_written)
        if board_spent or adopt_spent or status_spent:
            _note_starved(starved, project)
        if board_kept or board_result.read_refused:
            failed.add(repo)
    return (
        seen,
        errors,
        store_errors,
        refused,
        adopt_errors,
        status_errors,
        tuple(adopted),
        tuple(written),
        tuple(audit_errors),
        tuple(sorted(failed)),
    )


def refresh_row(store, tracker_factory, repo, number, *, operators, now, stale_after):
    """The row to decide from: cached when fresh, live-checked when stale.

    Returns (item, None) on the row to use, or (None, reason) when a
    stale row could not be re-read live, or when the store itself could
    not be read: the claim path fails closed instead of deciding from
    the stale row. With no factory there is no live check to run, so
    the cached row stands. The live check goes through the repo's own
    tracker from the factory, so a board row re-reads through the
    board.
    """
    ref = f"{repo}#{number}"
    try:
        found, fresh = store.item(repo, number, now=now, max_age=stale_after)
    except (board.StoreError, sqlite3.Error) as err:
        return None, f"{ref}: store unreadable, claim refused ({err})"
    if fresh or tracker_factory is None:
        return found, None
    try:
        tracker = tracker_factory(repo)
    except KeyError:
        return None, f"{ref}: no tracker for this repo, claim refused"
    try:
        live = tracker.item(repo, number)
    except iface.TrackerRejected as err:
        return None, f"{ref}: tracker rejected the read, row stale, claim refused ({err})"
    except iface.TrackerError as err:
        return None, f"{ref}: tracker unreachable, row stale, claim refused ({err})"
    try:
        store.upsert_item(
            sync._reading(live),
            operators=list(mirror._ops_for(operators, repo)),
            now=now,
        )
    except (board.StoreError, sqlite3.Error) as err:
        return None, f"{ref}: store unreadable, claim refused ({err})"
    try:
        found, _ = store.item(repo, number, now=now)
    except (board.StoreError, sqlite3.Error) as err:
        return None, f"{ref}: store unreadable, claim refused ({err})"
    if found is None:
        return None, f"{ref}: no store row, skipped as withdrawn"
    return found, None


def is_orphan(
    claim,
    *,
    now,
    gone_s,
    present_agents=None,
    live_units=None,
    agent_states=None,
    agent_tickets=None,
) -> bool:
    """Whether `claim` is provably dead under the section 4 rule. Pure.

    Dead means the store names a managed holder (an id this loop
    minted), the registry shows no live or stale entry for the
    ticket, no live unit exists for the ticket, and the claim is older
    than twice `gone_s`. Presence resolves through the one resolver
    (`entry_for_claim`, by ticket with `agent_tickets`, never by holder
    id): a live or stale entry for the ticket leaves the claim alone.
    `present_agents` is the legacy same-namespace set (ids with a live
    or stale entry) kept for callers without a ticket index; a holder
    found there is also left alone. `live_units` is the (repo, number)
    pairs with a live unit. Anything less certain (a present agent, a
    live unit, a young claim) is left for stuck handling, and a foreign
    holder is never an orphan: the loop never touches a foreign claim.
    """
    if claim is None or not claim.agent:
        return False
    if not is_managed_agent(claim.agent):
        return False
    present = present_agents if present_agents is not None else frozenset()
    if claim.agent in present:
        return False
    live = live_units if live_units is not None else frozenset()
    if (claim.repo, claim.number) in live:
        return False
    if agent_states is not None:
        seen = entry_for_claim(claim, agent_states=agent_states, agent_tickets=agent_tickets)
        if seen is not None and seen[1] in (registry.LIVE, registry.STALE):
            return False
    return now - claim.claimed_at > 2 * gone_s


def _research_awaiting_settlement(item, claim, finished) -> bool:
    """Whether this claimed row is a finished research row awaiting settlement.

    Pure: an open claimed row carrying the research label (and not the
    researched one) whose finished registry entry, read through the
    one finished-entry reader, names the research role behind the
    current holder. Such a row settles through its Findings comment,
    never through orphan recovery: releasing it as an orphan would
    drop a posted verdict before its comments are read, and the
    ticket would restart as fresh research with the finding never
    surfacing.
    """
    if claim is None or not claim.agent:
        return False
    if getattr(item, "state", "open") != "open":
        return False
    labels = getattr(item, "labels", None) or ()
    if iface.RESEARCH not in labels or iface.RESEARCHED in labels:
        return False
    newest = (finished or {}).get((item.repo, item.number))
    return _finished_role(newest) == "research" and _finished_agent(newest) == claim.agent


def _repo_unverified(repo, sync_failed_repos) -> bool:
    """Whether `repo`'s rows are unverified this pass.

    The one predicate every non-claim decision reads: a repo whose
    sync step failed (a tracker outage, a refused feed or board read,
    no tracker to sync from, or a REST budget that ran out before its
    turn) keeps its old rows and its old cursor, so orphan release,
    stuck handling and the finished-holder capture refuse those rows
    instead of deciding from a world that may have changed, while the
    gate marks their skips unverified instead of printing them as
    current. Fresh claims need no check here: `refresh_row` already
    fails closed on a stale row.
    """
    return sync_failed_repos is not None and repo in sync_failed_repos


def _refused_repos_with_claims(store, sync_failed_repos) -> list:
    """Sorted failed repos still holding claims, for the refusal lines.

    One resolver for which unverified repos a step actually refused:
    the intersection of the failed set with the repos holding decided
    claims. A failed repo with rows but no claims has nothing kept,
    so the step stays silent for it instead of printing a "claims
    kept" line over nothing at stake. One statement reads the whole
    claim table; when even that listing fails, every failed repo is
    reported so the step still fails visibly.
    """
    if not sync_failed_repos:
        return []
    try:
        held = {repo for (repo, _number) in store.claims_all()}
    except (board.StoreError, sqlite3.Error):
        return sorted(sync_failed_repos)
    return sorted(set(sync_failed_repos) & held)


def _refusal_cause(repo, budget_skipped_repos) -> str:
    """`sync failed` or `rest budget spent` for one unverified repo. Pure.

    The one wording resolver for the refusal lines: a repo whose sync
    never ran because a REST budget ran out names the spent budget (the
    `SHARE_SPENT_MARKER` text), so no line sends an operator chasing a
    tracker outage that never happened; every other unverified repo
    still reads `sync failed`.
    """
    if budget_skipped_repos is not None and repo in budget_skipped_repos:
        return SHARE_SPENT_MARKER
    return "sync failed"


def _orphan_claims(
    store,
    *,
    now,
    gone_s,
    present_agents=None,
    live_units=None,
    agent_states=None,
    agent_tickets=None,
    finished=None,
    sync_failed_repos=None,
):
    """The provably-dead claims, in store order. Pure reads.

    The scan half of `release_orphans`: each store row whose claim the
    orphan rule calls dead, resolved through the one resolver. Rows in
    `sync_failed_repos` are refused: their repo's sync step failed, so
    the rows are unverified this pass and the caller reports them
    instead of releasing them. A
    finished research row awaiting settlement is never an orphan,
    whatever its age: its verdict is settled through its comments,
    and only `finished` (the pass's newest finished entry per ticket)
    exempts it, never the claim's age. Runs through the shared retry
    policy; a persistent failure propagates for the caller to skip the
    step with every claim kept.
    """

    def scan():
        found = []
        for item in store.items():
            if _repo_unverified(item.repo, sync_failed_repos):
                continue
            claim = store.claim_of(item.repo, item.number)
            if _research_awaiting_settlement(item, claim, finished):
                continue
            if not is_orphan(
                claim,
                now=now,
                gone_s=gone_s,
                present_agents=present_agents,
                live_units=live_units,
                agent_states=agent_states,
                agent_tickets=agent_tickets,
            ):
                continue
            found.append(claim)
        return found

    return _retry_scan(scan)


def release_orphans(
    store,
    *,
    now,
    gone_s,
    present_agents=None,
    live_units=None,
    out,
    events=None,
    agent_states=None,
    agent_tickets=None,
    finished=None,
    sync_failed_repos=None,
    budget_skipped_repos=None,
) -> int:
    """Release every provably-dead claim, one logbook line each.

    Rows in `sync_failed_repos` are refused with one logbook line per
    claim-holding repo, claims kept: their repo's sync step failed, so
    the rows are unverified this pass. A repo in
    `budget_skipped_repos` names the spent budget instead of a failed
    sync. Returns the released count. The
    scan runs first, through the
    shared retry policy; each found claim's agent and epoch then go
    straight from the scan into `Store.release`, which releases
    only on a matching agent plus epoch and raises `Claimed`
    otherwise. A `Claimed` there means the row changed under the pass
    (re-claimed elsewhere), so it is no longer an orphan: the row is
    skipped with a logbook line, never retried in the same pass. A
    failed write likewise propagates, never retried here: the caller
    skips the step with the claim kept. A successful release clears
    the holder and leaves the epoch for the next claim to mint, which
    fences a stale holder still acting on the old epoch; the worktree
    and branch stay untouched. Rows with no claim are left alone:
    adoption happens only in resync, never here. `finished` is the
    pass's newest finished entry per ticket: a finished research row
    awaiting settlement is never released here, whatever its age, so
    its Findings comment survives until the settlement reads it. When
    `events` is a list, each release appends its journal entry tagged
    with cause `orphan`.
    """
    orphans = _orphan_claims(
        store,
        now=now,
        gone_s=gone_s,
        present_agents=present_agents,
        live_units=live_units,
        agent_states=agent_states,
        agent_tickets=agent_tickets,
        finished=finished,
        sync_failed_repos=sync_failed_repos,
    )
    for repo in _refused_repos_with_claims(store, sync_failed_repos):
        cause = _refusal_cause(repo, budget_skipped_repos)
        print(f"orphan recovery refused {repo}: {cause}, claims kept", file=out)
    released = 0
    for claim in orphans:
        ref = f"{claim.repo}#{claim.number}"
        try:
            store.release(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
        except board.Claimed:
            print(f"{ref}: orphan release raced a re-claim, left held", file=out)
            continue
        print(
            f"{ref}: released dead claim by `{claim.agent}`, epoch {claim.epoch} kept",
            file=out,
        )
        if events is not None:
            events.append(
                {
                    "event": "release",
                    "at": now,
                    "ticket": ref,
                    "agent": claim.agent,
                    "cause": "orphan",
                }
            )
        released += 1
    return released


def stale_claim_body(repo, number, *, holder, age_s, last_event) -> str:
    """The ticket comment behind a stale-claim release. Pure.

    Names the holder, the age, the missing live agent and pull
    request, and the last agent event, so the ticket records why its
    claim went away and how to reclaim it.
    """
    return (
        f"korapy drive released the stale claim by `{holder}` on {repo}#{number}: "
        f"claimed {needsyou.format_span(age_s)} with no live agent and no open pull "
        f"request ({last_event}). Resume or start the ticket to reclaim it."
    )


def release_stale_claim(store, claim, tracker, *, age_s, last_event, now, out, events=None):
    """Post the stale notice, then release the claim. One row only.

    The comment goes first, like the give-up path: a comment failure
    keeps the claim with nothing posted, so the retry cannot duplicate
    a comment that never landed. A lost release race keeps the row
    for a later pass. With no tracker the release is deferred, never
    blind: an unrecorded release would strand the ticket with no note
    of why its claim went away.
    """
    ref = f"{claim.repo}#{claim.number}"
    if tracker is None:
        print(f"{ref}: stale claim past the window, release deferred (no tracker)", file=out)
        return
    try:
        tracker.comment(
            claim.repo,
            claim.number,
            stale_claim_body(
                claim.repo,
                claim.number,
                holder=claim.agent,
                age_s=age_s,
                last_event=last_event,
            ),
        )
    except iface.TrackerError as problem:
        print(f"{ref}: stale-claim write failed ({problem}), claim kept", file=out)
        return
    try:
        store.release(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
    except board.Claimed:
        print(f"{ref}: stale-claim release raced a re-claim, left held", file=out)
        return
    print(f"{ref}: released stale claim by `{claim.agent}`, epoch {claim.epoch} kept", file=out)
    if events is not None:
        events.append(
            {
                "event": "release",
                "at": now,
                "ticket": ref,
                "agent": claim.agent,
                "cause": "stale-claim",
            }
        )


def release_stale_claims(
    store,
    *,
    items,
    live_units=None,
    agent_states=None,
    agent_tickets=None,
    pulls_by_key=None,
    hold_label=hold.HOLD_LABEL,
    hold_labels=None,
    hold_disagreements=None,
    stuck_project=None,
    driven=None,
    finished=None,
    agent_roles=None,
    tracker_factory=None,
    now,
    max_age_s,
    out,
    events=None,
    sync_failed_repos=None,
    budget_skipped_repos=None,
) -> int:
    """Release managed claims stale past the window, one comment each.

    A row qualifies when its claim is managed, older than ``max_age_s``
    (through ``boardsweep.stale_claimed``, the one stale check), with
    no live agent, no open pull request, no hold label and no review
    round behind it: the board would no longer show it as Claimed, so
    the loop releases it and records why in the ticket instead of
    restarting it. A row whose owning project disagrees on
    ``board.hold_label`` (``hold_disagreements``, resolved once per
    pass beside the labels) keeps its claim with a logbook line, like
    the stuck path: the hold check cannot name the owning entry's
    label, so it refuses to judge instead of releasing under the wrong
    one. Unknown liveness prints one line for the pass and keeps
    every claim; a row the pass never listed pulls for prints one
    line and is kept, so the pass never reads quiet about what it
    could not check. Rows in
    ``sync_failed_repos`` are refused with one line per claim-holding
    repo, like the orphan and stuck paths: their rows are unverified
    this pass. A finished research row awaiting settlement is never
    released here, whatever its age: its Findings comment settles it,
    like the orphan scan. A row whose repo its owning project no
    longer drives prints one line and is kept, like the stuck path.
    A failed comment, a lost release race, or a store failure
    releasing one row keeps that row for a later pass and continues
    with the rest. Returns the released count.
    """
    if driven is None:
        driven = {}
    window = boardsweep.claimed_window_or_default(max_age_s)
    pulls_map = pulls_by_key if isinstance(pulls_by_key, Mapping) else {}
    candidates = []
    for item in items or ():
        if getattr(item, "state", "open") != "open":
            continue
        if _repo_unverified(item.repo, sync_failed_repos):
            continue
        try:
            claim = store.claim_of(item.repo, item.number)
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"{item.repo}#{item.number}: claim unreadable ({problem}), left held", file=out)
            continue
        if claim is None or not claim.agent or not is_managed_agent(claim.agent):
            continue
        if _research_awaiting_settlement(item, claim, finished):
            continue
        candidates.append((item, claim))
    if not candidates:
        for repo in _refused_repos_with_claims(store, sync_failed_repos):
            cause = _refusal_cause(repo, budget_skipped_repos)
            print(f"stale-claim recovery refused {repo}: {cause}, claims kept", file=out)
        return 0
    live = status_live_keys(
        [(item.repo, item.number) for item, _ in candidates],
        live_units=live_units,
        agent_states=agent_states,
        agent_tickets=agent_tickets,
    )
    if live is None:
        print("stale-claim recovery skipped: agent liveness unknown, claims kept", file=out)
        return 0
    rows = []
    pull_keys = set()
    for item, claim in candidates:
        key = (item.repo, item.number)
        pulls = pulls_map.get(key)
        if pulls is None:
            print(f"{item.repo}#{item.number}: pulls not checked this pass, claim kept", file=out)
            continue
        if eligibility.open_pulls(pulls):
            pull_keys.add(key)
            continue
        owner = stuck_project(item.repo, item.number) if stuck_project is not None else None
        if owner is not None:
            allowed = driven.get(owner)
            if allowed is None or item.repo not in allowed:
                print(
                    f"{item.repo}#{item.number}: repository {item.repo!r} "
                    f"is not driven by project {owner!r}, left held",
                    file=out,
                )
                continue
        if owner is not None and owner in (hold_disagreements or {}):
            print(
                f"{item.repo}#{item.number}: project {owner!r} has conflicting"
                " board.hold_label entries, left held",
                file=out,
            )
            continue
        label = (hold_labels or {}).get(owner, hold_label) if owner else hold_label
        if hold.labels_held(getattr(item, "labels", None) or (), label):
            continue
        seen = entry_for_claim(claim, agent_states=agent_states, agent_tickets=agent_tickets)
        span = (
            needsyou.format_span(now - seen[2])
            if seen is not None and isinstance(seen[2], (int, float))
            else "unknown"
        )
        if span == "unknown":
            last_event = ""
        else:
            last_event = f"last heartbeat {span} ago"
        rows.append(
            {
                "repo": item.repo,
                "number": item.number,
                "claimed_at": claim.claimed_at,
                "agent": claim.agent,
                "labels": [],
                "last_event": last_event,
                "review_round": holder_role(
                    claim.agent,
                    item.repo,
                    item.number,
                    agent_states=agent_states,
                    agent_tickets=agent_tickets,
                    agent_roles=agent_roles,
                )
                == reviewrecord.REVIEWER_ROLE,
            }
        )
    stale = {
        (found.repo, found.number): found
        for found in boardsweep.stale_claimed(
            rows,
            live=live,
            pulls=pull_keys,
            hold_label=None,
            now=now,
            max_age_s=window,
        )
    }
    for repo in _refused_repos_with_claims(store, sync_failed_repos):
        cause = _refusal_cause(repo, budget_skipped_repos)
        print(f"stale-claim recovery refused {repo}: {cause}, claims kept", file=out)
    by_key = {(item.repo, item.number): (item, claim) for item, claim in candidates}
    released = 0
    for key in sorted(stale):
        item, claim = by_key[key]
        found = stale[key]
        tracker = None
        if tracker_factory is not None:
            try:
                tracker = tracker_factory(item.repo)
            except KeyError:
                tracker = None
        try:
            release_stale_claim(
                store,
                claim,
                tracker,
                age_s=found.age_s,
                last_event=found.last_event,
                now=now,
                out=out,
                events=events,
            )
        except (board.StoreError, sqlite3.Error) as problem:
            print(
                f"{key[0]}#{key[1]}: stale-claim release refused ({problem}), left held", file=out
            )
            continue
        try:
            kept = store.claim_of(item.repo, item.number)
        except (board.StoreError, sqlite3.Error):
            continue
        if kept is None or not kept.agent:
            released += 1
    return released


def drop_stale_claim(store, repo, number, *, stop_unit, out, now) -> bool:
    """Stop the units and drop a local claim the hub superseded.

    The reconnect rule from docs/08-hub-multihost.md section 2: stop
    the ticket's units through the injected stop seam, drop the local
    claim state without touching the hub row, and log. Never resumes
    and never re-proposes; the next pass may propose only tickets the
    hub shows as unclaimed. A failing row defers that ticket instead of
    aborting the whole ordered reconcile. Returns True when the ticket is clear (or
    was already clear) and False when the stop or the drop failed, in
    which case the claim is kept for the next pass. A release race
    (the row changed under the pass) is left held, never retried here.
    """
    ref = f"{repo}#{number}"
    try:
        claim = store.claim_of(repo, number)
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"{ref}: stale-claim read refused ({problem}), left held", file=out)
        return False
    if claim is None or not claim.agent:
        print(f"{ref}: no local claim, nothing to drop", file=out)
        return True
    try:
        stop_unit(repo, number)
    except Exception as problem:
        print(f"{ref}: stale-claim stop failed ({problem}), claim kept", file=out)
        return False
    try:
        store.release(repo, number, claim.agent, claim.epoch, now=now)
    except board.Claimed:
        print(f"{ref}: stale-claim drop raced a re-claim, left held", file=out)
        return False
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"{ref}: stale-claim drop refused ({problem}), left held", file=out)
        return False
    print(
        f"{ref}: stopped units and dropped the stale claim by `{claim.agent}`"
        f" (local epoch {claim.epoch} superseded)",
        file=out,
    )
    return True


class HubGone(Exception):
    """The hub is down for this pass: skip every claim-needing row."""


class HubConflict(Exception):
    """The hub refused a claim: another holder owns the ticket.

    Raised by the hub facade (which translates the hub's conflict)
    so the pass never names the hub module: `holder` is the hub's
    holder mapping, and the pass reports the owning agent from it.
    """

    def __init__(self, holder):
        super().__init__("hub refused the claim: another holder owns the ticket")
        self.holder = holder


class HubConfigError(Exception):
    """The hub is misconfigured or answered garbage (exit 4).

    Raised by the hub facade (which translates the hub's usage
    error) so the pass never names the hub module. A dead hub is
    `HubGone` instead: unreachable skips claims, misconfiguration
    refuses the pass.
    """


#: Automatic restarts per ticket in any sliding window.
RESTART_BUDGET = 3
RESTART_WINDOW_S = 24 * 60 * 60

#: Store scans retried before a step gives up: a transient sqlite lock
#: (a lock a concurrent writer holds) retries this many times before
#: the scan raises for the caller to skip the step. Anything else
#: (a corrupt row, a failed disk write) raises at once instead: a
#: retry cannot heal it. Writes never retry: a failed write skips the
#: row or the step with the claim kept, never retried in the same pass.
SCAN_READ_ATTEMPTS = 3


def _transient_lock(error) -> bool:
    """Whether a store error is a transient sqlite lock, safe to retry. Pure.

    Only a locked or busy database retries: another writer holds the
    lock, so the next attempt may proceed. Every other store error
    fails closed at once.
    """
    if not isinstance(error, sqlite3.OperationalError):
        return False
    message = str(error).lower()
    return "locked" in message or "busy" in message


def _retry_scan(read):
    """The value `read()` returns, retrying transient locks.

    The shared scan policy for the stuck sweep, the finished-claims
    scan and the orphan scan: transient locks retry up to
    `SCAN_READ_ATTEMPTS`, then the last error propagates for the
    caller to skip the step with every claim kept; any other store
    error raises at once.
    """
    for _ in range(SCAN_READ_ATTEMPTS - 1):
        try:
            return read()
        except sqlite3.Error as error:
            if not _transient_lock(error):
                raise
    return read()


#: The restart-budget state file inside the state dir.
RESTARTS_NAME = "drive-restarts.json"


def restarts_path():
    """The restart-budget state file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), RESTARTS_NAME)


RECLAIM_STAMP_NAME = "drive-reclaim.json"


def reclaim_stamp_path():
    """The reclaim-sweep stamp file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), RECLAIM_STAMP_NAME)


def prune_restarts(stamps, *, now):
    """The stamps still inside the sliding window. Pure."""
    return [stamp for stamp in stamps if now - stamp < RESTART_WINDOW_S]


def restart_allowed(stamps, *, now):
    """Whether another stop-plus-launch restart fits the budget. Pure.

    At most RESTART_BUDGET restarts per ticket in any sliding 24 hour
    window. Only stop-plus-launch restarts and fresh fix rounds are
    recorded, so only they count: a fix-round resume reuses the session
    and never consumes the budget.
    """
    return len(prune_restarts(stamps, now=now)) < RESTART_BUDGET


def record_restart(stamps, *, now):
    """The stamps after recording one stop-plus-launch restart. Pure.

    Prunes expired stamps, then appends now. Call only for restarts that
    stopped and launched, and for fresh fix rounds that launched;
    anything else never consumes the budget.
    """
    return [*prune_restarts(stamps, now=now), now]


def load_restarts(path):
    """The budget stamps by `repo#number`, tolerant of a missing file.

    A missing or corrupt file reads as empty: the budget self-heals on
    the next recorded restart.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    found = {}
    for key, stamps in raw.items():
        if isinstance(key, str) and isinstance(stamps, list):
            found[key] = [
                stamp
                for stamp in stamps
                if isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            ]
    return found


def save_restarts(path, budgets):
    """Persist the budget stamps, atomically. Raises OSError."""
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps(budgets, sort_keys=True))


#: Registry outcomes that mark a worker run as failed work, not finished
#: work: a provider or network failure, a timeout, a crash. A failed run
#: never hands to a reviewer: the loop resumes the same session with a
#: note naming the failure, bounded by `drive.worker_resume_max`
#: resumes spaced `drive.worker_resume_backoff_s` apart. Any other
#: outcome (ok, stopped, unrecorded) keeps today's reviewer handoff.
WORKER_FAILURE_OUTCOMES = ("failed", "timed-out")


def worker_failed_outcome(outcome) -> bool:
    """Whether a finished-run outcome is failed work, not finished work. Pure."""
    return outcome in WORKER_FAILURE_OUTCOMES


#: The worker-resume state file inside the state dir.
WORKER_RESUMES_NAME = "drive-worker-resumes.json"


def worker_resume_path():
    """The worker-resume state file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), WORKER_RESUMES_NAME)


def load_worker_resumes(path):
    """The worker resumes by `(repo, number)`, tolerant of a missing file.

    A missing or corrupt file reads as empty: the count self-heals on
    the next recorded resume. Each entry is `{"agent", "count", "at"}`:
    the holder the count belongs to, resumes recorded, and the last
    resume time.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    found = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        repo, sep, number = key.rpartition("#")
        if not sep or not repo or not number.isdigit():
            continue
        agent = entry.get("agent")
        count = entry.get("count")
        at = entry.get("at")
        if not isinstance(agent, str) or not agent:
            continue
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            continue
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        found[(repo, int(number))] = {"agent": agent, "count": count, "at": float(at)}
    return found


def save_worker_resumes(path, saved):
    """Persist the worker resumes, atomically. Raises OSError."""
    raw = {f"{repo}#{number}": entry for (repo, number), entry in (saved or {}).items()}
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps(raw, sort_keys=True))


#: Consecutive passes with unreadable host load, the blind-sensor
#: count the load gate fails closed on. One JSON doc, beside the other
#: drive state, read and written once per pass by the production loop.
UNKNOWN_STREAK_NAME = "drive-load-unknown.json"


def unknown_streak_path():
    """The blind-load streak file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), UNKNOWN_STREAK_NAME)


def next_unknown_streak(prev, load_per_cpu) -> int:
    """The blind-load streak after this pass's reading. Pure.

    A readable load clears the run; an unreadable one extends it. A
    missing or unusable prior count reads as no run, so the first
    reading after state loss starts at one blind pass, never at a
    wedging backlog.
    """
    if load_per_cpu is not None:
        return 0
    if isinstance(prev, bool) or not isinstance(prev, int) or prev < 0:
        return 1
    return prev + 1


def load_unknown_streak(path) -> int:
    """The recorded blind-load streak, tolerant of a missing file.

    A missing, unreadable, corrupt or unusable file reads as no run:
    the count self-heals on the next recorded pass, and a broken
    counter degrades to fail-open for one pass rather than failing the
    pass outright.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return 0
    if not isinstance(raw, dict):
        return 0
    streak = raw.get("unknown_passes")
    if isinstance(streak, bool) or not isinstance(streak, int) or streak < 0:
        return 0
    return streak


def save_unknown_streak(path, streak) -> None:
    """Persist the blind-load streak, atomically. Raises OSError."""
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps({"unknown_passes": streak}, sort_keys=True))


def worker_resume_plan(
    saved,
    repo,
    number,
    agent,
    *,
    now,
    resume_max=DEFAULT_WORKER_RESUME_MAX,
    backoff_s=DEFAULT_WORKER_RESUME_BACKOFF_S,
) -> tuple:
    """The next step for a failed worker: resume, wait or exhausted. Pure.

    `saved` is the `load_worker_resumes` map, `agent` the current holder:
    a count recorded for another holder reads as no resume yet, so a
    reclaimed ticket restarts its count. Returns `("resume", attempt)`
    with the 1-based attempt, `("wait", wait_s, attempt)` inside the
    backoff window, or `("exhausted", resume_max)` past the budget.
    """
    prior = (saved or {}).get((repo, number))
    count = 0
    if isinstance(prior, dict) and prior.get("agent") == agent:
        seen = prior.get("count")
        if isinstance(seen, int) and not isinstance(seen, bool) and seen >= 1:
            count = seen
    if count >= resume_max:
        return ("exhausted", resume_max)
    attempt = count + 1
    if isinstance(prior, dict) and prior.get("agent") == agent:
        at = prior.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            wait_s = float(at) + backoff_s - now
            if wait_s > 0:
                return ("wait", wait_s, attempt)
    return ("resume", attempt)


def record_worker_resume(saved, repo, number, agent, *, now):
    """The resume map after recording one resume for `agent`. Pure.

    A resume for a new holder restarts the count: the budget belongs to
    the holder that keeps failing, never to the ticket across owners.
    """
    kept = dict(saved or {})
    prior = kept.get((repo, number))
    count = 0
    if isinstance(prior, dict) and prior.get("agent") == agent:
        seen = prior.get("count")
        if isinstance(seen, int) and not isinstance(seen, bool) and seen >= 1:
            count = seen
    kept[(repo, number)] = {"agent": agent, "count": count + 1, "at": float(now)}
    return kept


def prune_worker_resumes(saved, finished):
    """The resume map keeping only tickets whose newest run failed. Pure.

    A ticket the loop handed on (a reviewer finished, a worker finished
    ok, or no entry at all) drops its count, so a later failure on the
    same ticket starts over. `finished` is the pass's newest finished
    entry per ticket.
    """
    kept = {}
    for key, entry in (saved or {}).items():
        newest = (finished or {}).get(key)
        if worker_failed_outcome(_finished_outcome(newest)):
            kept[key] = entry
    return kept


#: Short refusal kinds for refused resumes and launches, re-exported
#: from `starve` (the single home: AGENTS.md, "One fact, one place"),
#: so existing readers keep working.
REFUSED_KINDS = starve.REFUSED_KINDS


def refusal_kind(reason) -> str:
    """The short kind of a launch refusal reason. Pure.

    `reason` is the `CapFull` (or other launch) text: a share refusal
    names the project's share, a cap refusal names a ceiling, a repo
    cap, a full host, the resume reserve, quota or the day cap, a disk
    refusal names the disk floor, a load refusal names host load,
    saturation or pressure, and a pause refusal names the pause or
    hold. Anything else reads `slot`, so a new refusal shape still
    backs off instead of retrying hot.
    """
    text = reason if isinstance(reason, str) else str(reason or "")
    lowered = text.lower()
    if "disk critically low" in lowered:
        return "disk"
    if "share" in lowered:
        return "share"
    if "pause" in lowered or "held" in lowered or "hold" in lowered:
        return "pause"
    if "load" in lowered or "saturat" in lowered or "pressure" in lowered:
        return "load"
    for marker in (
        "ceiling",
        "repo cap",
        "cap",
        "host full",
        "reserve",
        "quota",
        "budget",
        "day cap",
        "full",
    ):
        if marker in lowered:
            return "cap"
    return starve.FALLBACK_REFUSED_KIND


def _refused_numbers(value, default):
    """`value` as a usable backoff bound, else `default`. Pure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    if not math.isfinite(float(value)) or float(value) < 0:
        return default
    return value


def refused_backoff_s(
    count, *, base_s=REFUSED_BACKOFF_BASE_S, max_s=DEFAULT_REFUSED_BACKOFF_MAX_S
) -> int:
    """Seconds to wait after `count` consecutive same-kind refusals. Pure.

    The wait doubles from `base_s` and caps at `max_s`, so repeated
    refusals lengthen the wait up to the bound. Unusable counts read
    as the first refusal, and an unusable bound reads the default, so
    a corrupt entry degrades to one short wait instead of wedging or
    spinning the ticket.
    """
    base = _refused_numbers(base_s, REFUSED_BACKOFF_BASE_S)
    bound = _refused_numbers(max_s, DEFAULT_REFUSED_BACKOFF_MAX_S)
    try:
        seen = int(count)
    except (TypeError, ValueError):
        seen = 1
    if isinstance(count, bool) or seen < 1:
        seen = 1
    wait = float(base) * (2.0 ** (seen - 1))
    if wait > float(bound):
        wait = float(bound)
    return int(wait)


def refused_resume_path():
    """The refused-resume backoff file: inside the state dir.

    The only path join for it (AGENTS.md, "One fact, one place").
    """
    return os.path.join(paths.state_dir(), "drive-refused-resumes.json")


def load_refused_resumes(path):
    """The refused-resume backoff map, tolerant of a missing file.

    Each entry is `{"kind", "reason", "count", "at", "next_at"}`: the
    short kind, the first full reason of this streak, consecutive
    same-kind refusals, the last refusal time, and the next retry time.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    found = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        repo, sep, number = key.rpartition("#")
        if not sep or not repo or not number.isdigit():
            continue
        kind = entry.get("kind")
        reason = entry.get("reason")
        count = entry.get("count")
        at = entry.get("at")
        next_at = entry.get("next_at")
        if kind not in REFUSED_KINDS:
            continue
        if not isinstance(reason, str) or not reason:
            continue
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            continue
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        if isinstance(next_at, bool) or not isinstance(next_at, (int, float)):
            continue
        found[(repo, int(number))] = {
            "kind": kind,
            "reason": reason,
            "count": count,
            "at": float(at),
            "next_at": float(next_at),
        }
    return found


def save_refused_resumes(path, saved):
    """Persist the refused-resume backoff map, atomically. Raises OSError."""
    raw = {f"{repo}#{number}": entry for (repo, number), entry in (saved or {}).items()}
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps(raw, sort_keys=True))


def record_refusal(
    saved,
    repo,
    number,
    reason,
    *,
    now,
    base_s=REFUSED_BACKOFF_BASE_S,
    max_s=DEFAULT_REFUSED_BACKOFF_MAX_S,
):
    """The backoff map after recording one refusal for the ticket. Pure.

    A repeat of the same kind extends the streak and its wait; a new
    kind restarts at one, so a changed cause retries soon instead of
    inheriting the old wait. The stored reason is the streak's first
    full text, so the log line can say why once per streak. `now`
    is the injected clock. A disabled bound (`max_s` 0) still
    records, so re-enabling resumes from the true count.
    """
    kept = dict(saved or {})
    try:
        moment = float(now)
    except (TypeError, ValueError):
        moment = 0.0
    kind = refusal_kind(reason)
    text = reason if isinstance(reason, str) and reason else type(reason).__name__
    prior = kept.get((repo, number))
    if isinstance(prior, dict) and prior.get("kind") == kind:
        seen = prior.get("count")
        count = (
            seen + 1 if isinstance(seen, int) and not isinstance(seen, bool) and seen >= 1 else 1
        )
        first = (
            prior.get("reason")
            if isinstance(prior.get("reason"), str) and prior.get("reason")
            else text
        )
    else:
        count = 1
        first = text
    wait = refused_backoff_s(count, base_s=base_s, max_s=max_s)
    kept[(repo, number)] = {
        "kind": kind,
        "reason": first,
        "count": count,
        "at": moment,
        "next_at": moment + wait,
    }
    return kept


def record_refusal_with_logged(
    saved,
    repo,
    number,
    reason,
    *,
    now=None,
    base_s=REFUSED_BACKOFF_BASE_S,
    max_s=DEFAULT_REFUSED_BACKOFF_MAX_S,
):
    """`(map, logged)` after recording one refusal. Pure.

    `logged` is True only for the streak's first refusal, so the pass
    logs why once and again only when the kind changes; repeats while
    waiting stay quiet. `now` defaults to the stored `at` when the
    caller only probes log-once behavior in tests.
    """
    prior = (saved or {}).get((repo, number))
    prior_kind = prior.get("kind") if isinstance(prior, dict) else None
    kind = refusal_kind(reason)
    moment = now
    if moment is None:
        at = prior.get("at") if isinstance(prior, dict) else None
        moment = at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0.0
    updated = record_refusal(saved, repo, number, reason, now=moment, base_s=base_s, max_s=max_s)
    return updated, (prior_kind != kind)


def refused_plan(
    saved, repo, number, *, now, base_s=REFUSED_BACKOFF_BASE_S, max_s=DEFAULT_REFUSED_BACKOFF_MAX_S
) -> tuple:
    """Whether a refused ticket may retry now. Pure.

    Returns `("go",)` past the stored `next_at`, or
    `("wait", wait_s, kind, reason)` inside it with the streak's
    kind and first reason. A disabled bound (`max_s` 0), a missing
    entry, or an unreadable time reads `("go",)`, so the backoff
    never wedges a ticket. The clock is injected.
    """
    if float(_refused_numbers(max_s, DEFAULT_REFUSED_BACKOFF_MAX_S)) <= 0:
        return ("go",)
    entry = (saved or {}).get((repo, number))
    if not isinstance(entry, dict):
        return ("go",)
    next_at = entry.get("next_at")
    if isinstance(next_at, bool) or not isinstance(next_at, (int, float)):
        return ("go",)
    try:
        remaining = float(next_at) - float(now)
    except (TypeError, ValueError):
        return ("go",)
    if remaining <= 0:
        return ("go",)
    kind = entry.get("kind")
    if kind not in REFUSED_KINDS:
        return ("go",)
    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason:
        return ("go",)
    return ("wait", remaining, kind, reason)


def drop_refusal(saved, repo, number):
    """The backoff map after the ticket succeeds or leaves. Pure."""
    kept = dict(saved or {})
    kept.pop((repo, number), None)
    return kept


def reset_refusals_on_free(saved, projects_for, freed_projects):
    """The backoff map after slots free. Pure.

    `projects_for` maps `(repo, number)` to its project; every entry
    whose project is in `freed_projects` drops, so a slot freeing for
    the project retries at once instead of sleeping through the old
    wait. Entries with an unknown project stay.
    """
    kept = dict(saved or {})
    freed = set(freed_projects or ())
    if not freed:
        return kept
    projects = projects_for if isinstance(projects_for, dict) else {}
    for key in list(kept):
        if projects.get(key) in freed:
            kept.pop(key, None)
    return kept


def record_push_notice(saved, repo, number, *, now, ahead):
    """The notice map after a resume that observed ahead commits. Pure.

    The marker is ticket-scoped, never holder-scoped: a fix round that
    relaunches under a fresh id still had its notice, so the next
    resume with the same state counts instead of notifying forever.
    The observed count rides along for the Doing line; the notice
    itself fires only when no marker is recorded.
    """
    kept = dict(saved or {})
    kept[(repo, number)] = {"at": float(now), "ahead": ahead}
    return kept


def drop_push_notice(saved, repo, number):
    """The notice map after a resume proved the tree clean. Pure."""
    kept = dict(saved or {})
    kept.pop((repo, number), None)
    return kept


def prune_push_notices(saved, live_keys):
    """The notice map keeping only tickets in `live_keys`. Pure.

    A released claim ends the episode: the next round on that ticket
    notifies anew instead of reading a stale marker.
    """
    live = set(live_keys or ())
    return {key: entry for key, entry in (saved or {}).items() if key in live}


def failed_worker_outcome(holder, repo, number, finished) -> str | None:
    """The failure outcome when `holder` is a failed finished worker, else None. Pure.

    The one join the gate and the claim path share for the failed-worker
    divert: the holder must be a managed agent naming the newest finished
    entry, whose role is not the reviewer role and whose outcome is a
    worker failure (`failed` or `timed-out`). Anything else reads as
    None, so ok, stopped, foreign and unrecorded workers keep today's
    reviewer handoff.
    """
    if not holder or not is_managed_agent(holder):
        return None
    newest = (finished or {}).get((repo, number))
    if newest is None or _finished_agent(newest) != holder:
        return None
    if _finished_role(newest) == reviewrecord.REVIEWER_ROLE:
        return None
    outcome = _finished_outcome(newest)
    if not worker_failed_outcome(outcome):
        return None
    return outcome


def worker_resume_message(repo, number, outcome) -> str:
    """The message a failed-worker resume carries into the session. Pure.

    Names the terminal outcome first, then tells the worker to commit
    what is there before any new work: the resume never resets or cleans
    the worktree, so uncommitted work from the failed run is still in
    place.
    """
    return (
        f"Your last run on {repo}#{number} ended {outcome}: a provider or "
        "network failure, a timeout or a crash, not a finished change. "
        "Commit what is there first, then continue the ticket: push the "
        "branch so a later pass can hand it to a reviewer."
    )


def review_commit_cause(tip, base) -> str | None:
    """Why the branch is not ready for a reviewer, or None when it is. Pure.

    A reviewer needs a pushed commit to review: a missing or unreadable
    tip or base reads as unreadable, and a tip still equal to the base
    reads as no commit. Anything else is review-ready.
    """
    if not tip or not base:
        return "the branch tip is unreadable"
    if tip == base:
        return "the branch has no commit"
    return None


def worker_give_up_body(repo, number, *, outcome, resumes) -> str:
    """The decision-protocol comment for an exhausted failed worker. Pure.

    Names the terminal outcome and the spent resumes, so the maintainer
    taking over sees why the loop stopped retrying. It never names the
    agent id: the id is opaque and this body is posted to the tracker,
    so it stays out of every give-up comment.
    """
    ref = f"{repo}#{number}"
    return (
        f"korapy drive gave up on {ref}: the worker run ended {outcome} "
        f"{resumes} time(s) in a row and the loop spent its "
        f"{resumes} resume(s). The maintainer should take it from here; "
        "the loop released its claim and will not retry it on its own. "
        "Once decided, remove the needs-decision label and the loop "
        "picks the ticket up again."
    )


def worktree_status_counts(workdir, *, run=None) -> tuple:
    """`(files, lines)` of uncommitted work in `workdir`, or `(None, None)`.

    `files` counts `git status --porcelain` lines, `lines` sums the
    added-plus-deleted lines of `git diff HEAD --numstat`, so staged
    and unstaged changes to tracked files both count. Untracked files
    count as files but never as lines: exactness there would need file
    reads, so a tree of only new files journals its file count with a
    line count of 0. Either side unreadable reads `(None, None)`: a
    tree the loop cannot see never blocks the resume, and the journal
    records the nulls. `run` is the injected git runner (None reads
    the host default).
    """
    runner = run if run is not None else push.default_run
    try:
        status = runner(["git", "-C", workdir, "status", "--porcelain"])
        diff = runner(["git", "-C", workdir, "diff", "HEAD", "--numstat"])
    except Exception:
        return (None, None)
    if status.returncode != 0 or diff.returncode != 0:
        return (None, None)
    files = len((status.stdout or "").splitlines())
    lines = 0
    for row in (diff.stdout or "").splitlines():
        fields = row.split()
        if len(fields) < 3:
            continue
        try:
            lines += int(fields[0]) + int(fields[1])
        except ValueError:
            continue
    return (files, lines)


#: The last-resume reason marking a resume that carried the push
#: notice instead of findings: the next resume with the same worktree
#: state counts normally.
UNPUSHED_NOTICE = "unpushed-notice"


def needs_push_notice(ahead, last_reason) -> bool:
    """Whether this resume is the free push notice. Pure.

    Fires when the worktree holds local commits ahead of the remote
    branch (`ahead` a positive integer) and the last resume was not
    already the notice (`last_reason != UNPUSHED_NOTICE`). Anything
    unreadable or unusable reads as no notice, so the resume behaves
    as today instead of stalling on a tree the loop cannot see.
    """
    if isinstance(ahead, bool) or not isinstance(ahead, int) or ahead < 1:
        return False
    return last_reason != UNPUSHED_NOTICE


def push_notice_message(repo, number, ahead, dirty) -> str:
    """The resume message when local commits sit unpushed. Pure.

    Names the count plainly and tells the worker to push, then wait
    for CI in the foreground; a dirty tree is reported on its own
    line, so uncommitted work is never silently folded into the push.
    """
    if ahead == 1:
        first = (
            f"{repo}#{number}: 1 local commit is not pushed: "
            "push it, wait for CI in the foreground."
        )
    else:
        first = (
            f"{repo}#{number}: {ahead} local commits are not pushed: "
            "push them, wait for CI in the foreground."
        )
    lines = [first]
    if dirty:
        lines.append("The worktree is dirty: commit the uncommitted changes, then push.")
    return "\n".join(lines)


def unpushed_ahead(workdir, *, run=None):
    """Local commits ahead of the remote branch, None when unreadable.

    Counts `HEAD` commits no remote ref reaches, so a branch the
    worker never pushed and a pushed branch with new local commits
    both read honestly with one command and no branch knowledge. An
    unreadable tree reads None: a tree the loop cannot see never
    blocks the resume. `run` is the injected git runner (None reads
    the host default).
    """
    runner = run if run is not None else push.default_run
    try:
        proc = runner(["git", "-C", workdir, "rev-list", "--count", "HEAD", "--not", "--remotes"])
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    try:
        return int((proc.stdout or "").strip())
    except ValueError:
        return None


def classify_stuck(*, known, age, unit_live, stale_s, gone_s):
    """`healthy` | `watch` | `restart` for one claimed ticket. Pure.

    `known` is whether the holder has any registry entry; `age` is the
    seconds since its last heartbeat. A heartbeat older than stale_s
    with a live unit watches once more; older than gone_s or a dead
    unit restarts. A fresh heartbeat with a dead unit also watches: the
    agent is alive, so the dead unit may be a listing the pass missed.
    A live unit with no registry entry at all watches too, never
    restarts: the agent may have just started and not heartbeated yet,
    so a live unit is never restarted on a missing heartbeat alone.
    Only a dead unit with no entry restarts.
    """
    if known and age < stale_s and unit_live:
        return "healthy"
    if not known and unit_live:
        return "watch"
    if age >= gone_s or (not unit_live and age >= stale_s):
        return "restart"
    return "watch"


def _stuck_rows(store, *, sync_failed_repos=None):
    """The store rows for the stuck sweep, tolerating transient locks.

    Rows in `sync_failed_repos` are refused: their repo's sync step
    failed, so the rows are unverified this pass and the caller
    reports them instead of restarting them. Scans through the shared
    retry policy, then raises for the caller to skip the sweep with
    every claim kept. Store errors (corrupt
    rows) raise at once: a retry cannot heal them.
    """

    def scan():
        return [
            item for item in store.items() if not _repo_unverified(item.repo, sync_failed_repos)
        ]

    return list(_retry_scan(scan))


def give_up_body(repo, number, *, observed, restarts):
    """The decision-protocol comment for a ticket past the restart budget.

    Pure. The body carries the tail of what the pass observed, so the
    maintainer taking over sees why the loop walked away. It never names the
    agent id: the id is opaque (a hash over the host segment, the repo
    and the epoch seconds) and this body is posted to
    the tracker, so it stays out of every give-up comment.
    """
    ref = f"{repo}#{number}"
    return (
        f"korapy drive gave up on {ref}: {observed}. "
        f"It used {restarts} stop-plus-launch restarts in the last 24h "
        f"(budget {RESTART_BUDGET}). The maintainer should take it from here; "
        "the loop released its claim and will not retry it on its own. "
        "Once decided, remove the needs-decision label and the loop "
        "picks the ticket up again."
    )


def holder_role(holder, repo, number, *, agent_states, agent_tickets, agent_roles):
    """The registry role behind this claim holder, or None. Pure.

    One of the readers of `agent_roles` by holder (the other is the
    stale-claim release): it resolves the holder to its registry
    entry through `entry_for_claim` (by ticket, never by holder id)
    and reads that entry's role, so a unit-name-keyed role map is
    never keyed by an opaque drive id. Unknown holders and entries
    without a recorded role read as None, which every caller treats
    as not a reviewer.
    """
    entry = entry_for_claim(
        _holder_claim(holder, repo, number),
        agent_states=agent_states,
        agent_tickets=agent_tickets,
    )
    if entry is None:
        return None
    return (agent_roles or {}).get(entry[0])


def _finished_claims(store, agent_states, agent_tickets=None, *, sync_failed_repos=None):
    """Managed claims with a finished registry entry. Pure reads.

    The scan `finished_holders` reads: each store row whose holder is
    a managed agent whose ticket has a finished entry, resolved through
    `entry_for_claim`. Rows in `sync_failed_repos` are refused: their
    repo's sync step failed, so the rows are unverified this pass and
    the reviewer takeover waits for a later pass. A missing state map
    reads as nothing finished.
    The scan runs through the shared retry policy; a persistent
    failure propagates for the caller to skip the step with every
    claim kept.
    """

    def scan():
        found = []
        for item in store.items():
            if _repo_unverified(item.repo, sync_failed_repos):
                continue
            claim = store.claim_of(item.repo, item.number)
            if claim is None or not claim.agent or not is_managed_agent(claim.agent):
                continue
            seen = entry_for_claim(claim, agent_states=agent_states, agent_tickets=agent_tickets)
            if seen is None or seen[1] != registry.FINISHED:
                continue
            found.append(claim)
        return found

    return _retry_scan(scan)


def reviewed_claims(authors, finished, live_units=None) -> dict:
    """{(repo, number): agent} finished holders a reviewer already reviewed. Pure.

    `authors` is this pass's {(repo, number): worker id} capture and
    `finished` the newest finished entry per ticket: a ticket whose
    current holder matches a finished reviewer entry is merge-ready, so
    its row is free for a fix round. Whether the round opens is the
    gate's call: a finished reviewer with outcome `ok` and no review
    record skips as `review-missing` instead. A finished worker entry
    (or an unknown role, which reads as unreviewed work) keeps the
    claim for the reviewer takeover instead. Tickets in `live_units` are never
    freed: the real pass keeps a live unit's claim whatever the
    registry says, and the plan pass filters the same way so both
    passes gate those rows as still claimed. Missing maps read as
    nothing reviewed.
    """
    live = live_units if live_units is not None else frozenset()
    found = {}
    for ticket, agent in (authors or {}).items():
        if ticket in live:
            continue
        newest = (finished or {}).get(ticket)
        if (
            newest is not None
            and _finished_agent(newest) == agent
            and _finished_role(newest) == reviewrecord.REVIEWER_ROLE
        ):
            found[ticket] = agent
    return found


def release_reviewed(
    store,
    *,
    claims,
    live_units,
    now,
    out,
    events=None,
    sync_failed_repos=None,
    budget_skipped_repos=None,
) -> dict:
    """Release reviewed claims, never touching a live unit. Returns the freed map.

    Claims in `sync_failed_repos` are skipped with a logbook line,
    claims kept: their repo's sync step failed, so the rows are
    unverified this pass. A repo in `budget_skipped_repos` names the
    spent budget instead of a failed sync. `claims` is {(repo, number):
    agent} from `reviewed_claims`: rows a
    reviewer already reviewed, free for a fix round. Each claim is
    re-read live first: a changed holder is left held, and a ticket
    with a live unit keeps its claim with a logbook line, whatever the
    registry says, so a reviewer still shutting down is never
    unclaimed. A successful release clears the holder and leaves the
    epoch for the next claim to mint. A `Claimed` there means the row
    changed under the pass, so it is left held with a logbook line,
    never retried in the same pass. A failed write is likewise left
    held with a logbook line while the rest of the sweep moves on, so
    one bad row never blocks the others. When `events` is a list, each
    release appends its journal entry tagged with cause `reviewed`. The
    returned {(repo, number): agent}
    names only the rows actually freed, so the gate can simulate the
    post-release rows the store reads still show as claimed (their
    queued mirror write drains on a later pass).
    """
    live = live_units if live_units is not None else frozenset()
    released = {}
    for (repo, number), agent in (claims or {}).items():
        ref = f"{repo}#{number}"
        if _repo_unverified(repo, sync_failed_repos):
            cause = _refusal_cause(repo, budget_skipped_repos)
            print(f"{ref}: {cause}, reviewer release skipped, claim kept", file=out)
            continue
        if (repo, number) in live:
            print(f"{ref}: finished reviewer `{agent}` with a live unit, claim kept", file=out)
            continue
        try:
            current = store.claim_of(repo, number)
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"{ref}: reviewer claim unreadable ({problem}), left held", file=out)
            continue
        if current is None or current.agent != agent:
            print(f"{ref}: reviewer claim changed under the pass, left held", file=out)
            continue
        try:
            store.release(repo, number, agent, current.epoch, now=now)
        except board.Claimed:
            print(f"{ref}: reviewer release raced a re-claim, left held", file=out)
            continue
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"{ref}: finished release refused ({problem}), left held", file=out)
            continue
        print(
            f"{ref}: released finished reviewer `{agent}`, row open for a fix round",
            file=out,
        )
        if events is not None:
            events.append(
                {
                    "event": "release",
                    "at": now,
                    "ticket": ref,
                    "agent": agent,
                    "cause": "reviewed",
                }
            )
        released[(repo, number)] = agent
    return released


def finished_holders(store, *, agent_states, agent_tickets=None, sync_failed_repos=None) -> dict:
    """{(repo, number): worker id} for finished managed holders. Pure reads.

    The pass captures the pre-takeover worker ids before any reviewer
    takes over, so a reviewer start in the same pass can pass the
    worker id as its author. Scans with `_finished_claims`, resolving
    each holder through `entry_for_claim`; a missing state map reads
    as nothing finished, so the map is empty. Rows in
    `sync_failed_repos` are refused: the reviewer takeover waits for a
    later pass.
    """
    return {
        (claim.repo, claim.number): claim.agent
        for claim in _finished_claims(
            store, agent_states, agent_tickets, sync_failed_repos=sync_failed_repos
        )
    }


def _capture_finished_holders(
    store,
    *,
    agent_states,
    agent_tickets=None,
    err,
    sync_failed_repos=None,
    budget_skipped_repos=None,
) -> dict:
    """The pre-takeover worker ids for this pass, never raising.

    Both passes read this capture: the launching pass before any
    reviewer takes over, the plan pass to show the verdicts the real
    pass would print. Rows in `sync_failed_repos` are refused with one
    log line per claim-holding repo, so the reviewer takeover waits for a later pass
    instead of deciding from unverified rows. A repo in
    `budget_skipped_repos` names the spent budget instead of a failed
    sync. A missing state map reads
    as nothing finished.
    A persistent store failure skips the capture with one log line and
    reads as nothing finished, so the pass continues with every claim
    kept instead of failing the pass.
    """
    if agent_states is None:
        return {}
    try:
        captured = finished_holders(
            store,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            sync_failed_repos=sync_failed_repos,
        )
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy drive: finished holder capture skipped ({problem})", file=err)
        return {}
    for repo in _refused_repos_with_claims(store, sync_failed_repos):
        cause = _refusal_cause(repo, budget_skipped_repos)
        print(f"korapy drive: finished holder capture refused {repo}: {cause}", file=err)
    return captured


def _finished_outcome(value) -> str | None:
    """The outcome of one finished entry value, or None when unrecorded. Pure.

    Production values are (agent id, role, outcome) triples; an older
    injected (agent id, role) pair reads as no outcome, which never
    triggers the missing-record check.
    """
    if value is None or len(value) < 3:
        return None
    return value[2]


def _finished_role(value) -> str | None:
    """The role of one finished entry value, or None when unrecorded. Pure.

    Production values are (agent id, role, outcome) triples; an older
    injected (agent id, role) pair still carries its role, while a
    shorter value reads as no role, which never takes a role branch.
    """
    if value is None or len(value) < 2:
        return None
    return value[1]


def _finished_agent(value) -> str | None:
    """The agent id of one finished entry value, or None when unrecorded. Pure."""
    if value is None or len(value) < 1:
        return None
    return value[0]


def resolve_finished(finished_for, released, *, agent_states=None, agent_tickets=None) -> dict:
    """{(repo, number): (agent id, role, outcome)} newest finished entry. Pure.

    `finished_for` is the cross-pass map from finished registry entries
    ((agent id, role, outcome), `None` when the entry records none of
    them; an older (agent id, role) pair reads as no outcome);
    `released` is this pass's {(repo, number): worker id} capture. A
    same-pass capture always wins: it just happened, so it is the
    newest event. It keeps the cross-pass role and outcome only for
    the same ticket's entry: the cross-pass agent id is a unit name
    while the capture holds the opaque drive id, so raw ids never
    compare equal. The capture holder is resolved to its registry entry
    through the one resolver (`entry_for_claim`, by ticket) and the
    role and outcome carry over only when that entry is the cross-pass
    one; anything newer reads as unknown (`None`), which the gate
    reads as unreviewed work. Without a ticket index only raw ids
    compare, which keeps the same-namespace unit tests exact.
    """

    def carried(prior):
        return _finished_role(prior), _finished_outcome(prior)

    resolved = {}
    for ticket, prior in (finished_for or {}).items():
        role, outcome = carried(prior)
        resolved[ticket] = (_finished_agent(prior), role, outcome)
    for ticket, agent in (released or {}).items():
        role, outcome = None, None
        prior = resolved.get(ticket)
        if prior is not None:
            if prior[0] == agent:
                role, outcome = prior[1], prior[2]
            else:
                entry = entry_for_claim(
                    _holder_claim(agent, ticket[0], ticket[1]),
                    agent_states=agent_states,
                    agent_tickets=agent_tickets,
                )
                if entry is not None and entry[0] == prior[0]:
                    role, outcome = prior[1], prior[2]
        resolved[ticket] = (agent, role, outcome)
    return resolved


def fix_mode(holder, *, repo, number, agent_states, live_units, agent_tickets=None) -> str:
    """`"resume"` when the holder is still usable, else `"fresh"`. Pure.

    A fix round resumes the holder's session when the ticket's registry
    entry (resolved through `entry_for_claim`: the holder id never
    names an entry) is live or stale, or a live unit exists for the
    ticket; either proves something usable survived. Anything else
    restarts fresh on the same ticket and branch. A fresh restart
    counts against the restart budget; a resume reuses the session and
    never does.
    """
    entry = entry_for_claim(
        _holder_claim(holder, repo, number),
        agent_states=agent_states,
        agent_tickets=agent_tickets,
    )
    if entry is not None and entry[1] in (registry.LIVE, registry.STALE):
        return "resume"
    if (repo, number) in (live_units or frozenset()):
        return "resume"
    return "fresh"


def reviewer_author_block(author) -> str:
    """The prompt block naming the change's author for the reviewer. Pure.

    The reviewer learns the pre-takeover worker id here and passes it as
    `review record --author`: the record refuses author==reviewer, so a
    reviewer that cannot name its author cannot record. A blank author
    raises ValueError before any launch.
    """
    worker = str(author or "").strip()
    if not worker:
        raise ValueError("a reviewer launch needs the pre-takeover worker id as author")
    return (
        f"\nThe change under review was written by agent `{worker}`. When you record "
        "your verdict (`korapy review record ... --author ...`), pass that id as "
        "`--author`: a record naming its own reviewer is refused. Never record a "
        "verdict with your own agent id as the author."
    )


def fix_message(repo, number) -> str:
    """The message a fix-round resume carries into the worker's session. Pure."""
    return (
        f"Address the review findings for {repo}#{number}: read the latest review "
        "record for this ticket, fix every finding it states, and push the branch "
        "so a later pass can schedule a re-review."
    )


def production_finished_for(
    registered, *, now, cfg=None, path=None, git=None, mapping=None
) -> dict:
    """{(repo, number): (agent id, role, outcome)} for the newest entry. Reads only.

    Built from the host registry: finished entries kept for RETAIN_S,
    newest first by end time, entries without a ticket skipped. Keys
    are store keys through the one short-to-tracker resolver, so the
    gate and the finished scans join them straight to claimed rows.
    `cfg` and `path` are the registry seams tests inject; production
    reads the host registry. `git` names the origin-lookup seam for
    entries without an explicit tracker repo. `mapping` is the pass's
    one per-project short-to-tracker map (`production_repo_maps`):
    every builder in one pass gets the same one, so a config edit
    between them cannot make two joins disagree; with none, the
    builder resolves its own. Each entry keys under the project its
    ticket names, so two projects sharing a short name keep their own
    tracker repos. The role is `""` for entries that record none; the
    gate treats only a known reviewer role as reviewed. The outcome
    is the `done` outcome (`ok`, `failed` or `stopped`, `None` when
    the entry never recorded one); the missing-record check fires
    only on `ok`.
    """
    mapping = _resolved_maps(registered, mapping, syncli.git if git is None else git)
    found: dict = {}
    for entry, state in registry.visible(now, cfg, path):
        if state != registry.FINISHED:
            continue
        ticket = registry.ticket_of(entry)
        if ticket is None:
            continue
        key = project_tracker_key(_entry_project(entry), ticket, mapping)
        at = entry.get("ended_at") or entry.get("last_seen") or 0
        prior = found.get(key)
        if prior is not None and prior[3] >= at:
            continue
        found[key] = (entry["id"], entry.get("role") or "", entry.get("outcome"), at)
    return {key: (agent, role, outcome) for key, (agent, role, outcome, _) in found.items()}


def cap_label(day_cap) -> str:
    """The cap suffix for day-cap lines. Pure.

    Names the cap as `(N/day)`; with no cap configured it reads
    `(day cap)`, so a line never prints `None`.
    """
    return f"({day_cap}/day)" if day_cap is not None else "(day cap)"


def restart_refusal(item, *, read_labels, hold_label, requested, linked=()):
    """Why a stuck row must not restart: (reason, keep) or None. Pure reads.

    The row-state subset of the section 3 gate, re-checked at restart
    time through the same `hold.reason` resolver the gate uses: a
    non-open or externally owned row, a held row, a row waiting on the
    maintainer, or a row no project requested this pass is not restarted.
    `requested` is the set of (repo, number) any project requested this
    pass, or None when unknown (then the withdrawn check is skipped).
    `linked` holds the (repo, number) pairs of the pull requests the
    restart acts on, threaded into the hold re-check the way the gate
    threads the row's linked pulls. `read_labels` is the injected label
    seam and is required: with no reader the hold cannot be re-checked,
    so the restart is deferred with the claim kept. `hold.reason` fails
    closed on an unreadable read (the claim is kept) and names a hold
    otherwise (the claim is released); the restart wording appended
    here keeps every refusal greppable for "not restarted".
    """
    ref = f"{item.repo}#{item.number}"
    if item.state != "open":
        return f"{ref}: state is {item.state}, not open, not restarted", False
    if item.external:
        return f"{ref}: externally owned, not restarted", False
    if read_labels is None:
        return (
            f"{ref}: hold labels unreadable (no label reader), restart deferred, not restarted",
            True,
        )
    held = hold.reason(read_labels, (item.repo, item.number), linked, hold_label=hold_label)
    if held is not None:
        if "unreadable" in held:
            return f"{held}, restart deferred, not restarted", True
        return f"{held}, not restarted", False
    if iface.NEEDS_DECISION in (item.labels or ()):
        return (
            f"{ref}: carries {iface.NEEDS_DECISION}, waiting on the maintainer, not restarted",
            False,
        )
    if requested is not None and (item.repo, item.number) not in requested:
        return f"{ref}: withdrawn by this pass's eligibility, not restarted", False
    return None


def handle_stuck(
    store,
    *,
    agent_states,
    stale_s,
    gone_s,
    live_units,
    now,
    host,
    stuck_project,
    stop_unit,
    restarter,
    tracker_factory,
    restarts_path,
    out,
    err,
    events=None,
    hub_epoch_of=None,
    read_labels=None,
    hold_label=hold.HOLD_LABEL,
    hold_labels=None,
    hold_disagreements=None,
    requested=None,
    agent_tickets=None,
    driven,
    sync_failed_repos=None,
    budget_skipped_repos=None,
):
    """Restart or give up on stuck managed claims. Returns (restarted, capped).

    Only managed holders older than this pass are considered: the pass
    never restarts, watches or gives up on what it just claimed, and
    foreign claims are never touched. `driven` ({project name: tracker
    repos it drives}, through the one `driven_repos` resolver;
    required, and an empty mapping drives nothing) keeps the sweep on each project's own
    repositories: a stuck row for a repo the owning project does not
    drive is left held with a logbook line, never restarted, released
    or given up on. A holder with no registry entry
    but a live unit only watches, never restarts. Before any budget is
    spent, each restart verdict re-checks row eligibility
    (`restart_refusal` over the row state, the ticket and linked pull
    hold labels and the needs-decision label, plus the `requested` set
    for withdrawals): an
    ineligible row is not
    restarted and its claim is released (the epoch is kept, so the next
    claim fences correctly), except unreadable labels, which fail
    closed with the claim kept, and except rows with a live unit, which
    keep their claim with a logbook line whatever the eligibility says.
    A claim whose owning project's entries disagree on `board.hold_label`
    (`hold_disagreements`, resolved once per pass beside the labels)
    keeps its claim with a logbook line: the re-check cannot name the
    owning entry's label, so it refuses to judge instead of restarting
    under the wrong one.
    A ticket with a finished registry entry (from `entry_for_claim`,
    by ticket with `agent_tickets`, never by holder id) is never
    restarted: the claim is kept for the reviewer takeover. Finished
    rows still enter the sweep, so a withdrawn or held finished row
    with a dead unit releases through the eligibility re-check above.
    Rows in `sync_failed_repos` never enter the sweep: their repo's
    sync step failed, so the rows are unverified this pass and one
    logbook line per claim-holding repo reports the refusal with every
    claim kept. A repo in `budget_skipped_repos` names the spent budget
    instead of a failed sync.
    In hub mode `hub_epoch_of` maps
    (repo, number) to the hub row's fencing epoch (None when the hub
    shows no row); a local epoch the hub superseded skips instead of
    restarting, and an unreadable hub epoch skips without stopping, so
    the pass never stop-plus-launches work it no longer owns. With no
    seam the sweep behaves as today (single-host). A stuck row refreshes its claim
    heartbeat on every restart attempt (success or failure) before any
    stop or launch, so the orphan rule defers to stuck handling and a
    failing ticket can no longer escape into a fresh agent id. The
    budget stamp is written before the stop-plus-launch and rolled back
    when the stop or launch fails, so a failed stop or launch leaves
    the budget alone; a crash between the write and the stop can still
    leave a stamp for a restart that never launched. A stamp the pass
    cannot persist aborts the restart and keeps the claim. While the
    budget allows it the row
    restarts (stop through the stop seam, launch again on the same
    claim and epoch reusing the identical agent id); past the budget
    the loop posts through the decision-write seam, then releases,
    except rows with a live unit, which keep their claim with a
    logbook line. `tracker_factory` maps a tracker repo to its tracker (labels or
    board, built by the one factory): the give-up decision writes use
    the tracker the factory returns for the claim's repo. With no
    factory, or for a repo the factory does not know, the give-up is
    deferred and the claim is kept. A failed decision write keeps the
    claim for a later pass, and only stop-plus-launch restarts (plus
    fresh fix rounds in the claim path) are recorded, so resumes never
    consume the budget. Restarts never spend the daily start cap: only
    fresh `start` and `research` launches in the claim path count, so
    the sweep restarts whatever the cap says. `capped` is always False,
    kept so callers keep unpacking the pair. When `events` is a
    list, each restart and give-up appends its journal entry through
    the pass journal writer, as does each stuck-eligibility release
    (tagged with cause `stuck`). The loop-head listing retries transient
    sqlite locks and a single unreadable claim is left held with a
    logbook line while the rest of the sweep moves on; anything else
    store-shaped propagates to the caller, like orphans.
    """
    if driven is None:
        driven = {}
    live = live_units if live_units is not None else frozenset()
    budgets = load_restarts(restarts_path) if restarts_path is not None else {}
    restarted = 0
    capped = False
    for repo in _refused_repos_with_claims(store, sync_failed_repos):
        cause = _refusal_cause(repo, budget_skipped_repos)
        print(f"{repo}: {cause}, stuck handling refused, claim kept", file=out)
    for item in _stuck_rows(store, sync_failed_repos=sync_failed_repos):
        try:
            claim = store.claim_of(item.repo, item.number)
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"{item.repo}#{item.number}: claim unreadable ({problem}), left held", file=out)
            continue
        if claim is None or not claim.agent or not is_managed_agent(claim.agent):
            continue
        if claim.claimed_at >= now:
            continue
        ref = f"{claim.repo}#{claim.number}"
        if hub_epoch_of is not None:
            try:
                hub_epoch = hub_epoch_of(claim.repo, claim.number)
            except Exception as problem:
                print(f"{ref}: hub epoch unreadable ({problem}), restart skipped", file=out)
                continue
            if hub_epoch is not None and hub_epoch != claim.epoch:
                print(
                    f"{ref}: hub epoch {hub_epoch} supersedes local epoch {claim.epoch},"
                    " restart skipped",
                    file=out,
                )
                continue
        owner = stuck_project(claim.repo, claim.number) if stuck_project is not None else None
        if owner is not None:
            allowed = driven.get(owner)
            if allowed is None or claim.repo not in allowed:
                print(
                    f"{ref}: repository {claim.repo!r} "
                    f"is not driven by project {owner!r}, left held",
                    file=out,
                )
                continue
        seen = entry_for_claim(claim, agent_states=agent_states, agent_tickets=agent_tickets)
        if seen is None or not isinstance(seen[2], (int, float)):
            known, age = False, float("inf")
            observed = "no registry entry for the holder"
        else:
            known, age = True, now - seen[2]
            observed = f"last heartbeat {int(age)}s ago"
        unit_live = (claim.repo, claim.number) in live
        observed += " with a live unit" if unit_live else " and no live unit"
        verdict = classify_stuck(
            known=known, age=age, unit_live=unit_live, stale_s=stale_s, gone_s=gone_s
        )
        if verdict == "healthy":
            continue
        if verdict == "watch":
            print(f"{ref}: {observed}, watching once more", file=out)
            continue
        if owner is not None and owner in (hold_disagreements or {}):
            print(
                f"{ref}: project {owner!r} has conflicting board.hold_label entries, left held",
                file=out,
            )
            continue
        refusal = restart_refusal(
            item,
            read_labels=read_labels,
            hold_label=(hold_labels or {}).get(owner, hold_label) if owner else hold_label,
            requested=requested,
            linked=[(item.repo, pull.number) for pull in getattr(item, "pulls", None) or ()],
        )
        if refusal is not None:
            reason, keep = refusal
            if keep:
                print(f"{reason}, claim kept", file=out)
                continue
            if (claim.repo, claim.number) in live:
                print(f"{reason}, live unit, claim kept", file=out)
                continue
            try:
                store.release(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
            except board.Claimed:
                print(f"{reason}, release raced a re-claim, left held", file=out)
                continue
            except (board.StoreError, sqlite3.Error) as problem:
                print(f"{reason}, release refused ({problem}), left held", file=out)
                continue
            print(f"{reason}, claim released", file=out)
            if events is not None:
                events.append(
                    {
                        "event": "release",
                        "at": now,
                        "ticket": ref,
                        "agent": claim.agent,
                        "cause": "stuck",
                    }
                )
            continue
        if seen is not None and seen[1] == registry.FINISHED:
            print(f"{ref}: worker `{claim.agent}` finished, not stuck, claim kept", file=out)
            continue
        key = f"{claim.repo}#{claim.number}"
        stamps = budgets.get(key, [])
        if not restart_allowed(stamps, now=now):
            if (claim.repo, claim.number) in live:
                print(f"{ref}: past the restart budget, live unit, claim kept", file=out)
                continue
            tracker = None
            if tracker_factory is not None:
                try:
                    tracker = tracker_factory(claim.repo)
                except KeyError:
                    print(
                        f"{ref}: no tracker for this repo, give-up deferred, claim kept",
                        file=out,
                    )
                    continue
            give_up(
                store,
                claim,
                tracker,
                observed=observed,
                restarts=len(prune_restarts(stamps, now=now)),
                now=now,
                out=out,
                events=events,
            )
            continue
        project = stuck_project(claim.repo, claim.number) if stuck_project is not None else None
        if project is None:
            print(f"{ref}: stuck but the owning project is unknown, left held", file=out)
            continue
        launch = restarter
        if stop_unit is None or launch is None:
            print(f"{ref}: stuck but the stop or launch seam is missing, left held", file=out)
            continue
        try:
            claim = store.refresh_claim(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
        except board.Claimed:
            print(f"{ref}: restart raced a re-claim, left held", file=out)
            continue
        except (board.ExternalItem, board.StoreError, sqlite3.Error) as problem:
            print(f"{ref}: restart claim refused ({problem}), left held", file=out)
            continue
        had = key in budgets
        stamped = record_restart(stamps, now=now)
        prior_text = None
        prior_exists = False
        if restarts_path is not None:
            try:
                with open(restarts_path, encoding="utf-8") as handle:
                    prior_text = handle.read()
                prior_exists = True
            except (OSError, UnicodeError):
                prior_text = None
                prior_exists = False
        budgets[key] = stamped
        if restarts_path is not None:
            try:
                save_restarts(restarts_path, budgets)
            except OSError as problem:
                if had:
                    budgets[key] = stamps
                else:
                    budgets.pop(key, None)
                print(f"korapy drive: cannot save the restart budget: {problem}", file=err)
                print(f"{ref}: restart budget save failed ({problem}), claim kept", file=out)
                continue

        def unrecord():
            if had:
                budgets[key] = stamps
            else:
                budgets.pop(key, None)
            if restarts_path is None:
                return
            try:
                save_restarts(restarts_path, budgets)
                return
            except OSError as problem:
                print(f"korapy drive: cannot save the restart budget: {problem}", file=err)
            try:
                if prior_exists and prior_text is not None:
                    paths.atomic_write_text(restarts_path, prior_text)
                else:
                    os.remove(restarts_path)
            except OSError as problem:
                print(f"korapy drive: cannot restore the restart budget: {problem}", file=err)
                print(f"{ref}: restart budget rollback failed, the stamp stands", file=out)
                budgets[key] = stamped

        try:
            stop_unit(claim.repo, claim.number)
        except Exception as problem:
            unrecord()
            print(f"{ref}: restart stop failed ({problem}), claim kept", file=out)
            if events is not None:
                note = starve.transient_text(str(problem))
                if note is not None:
                    events.append({"event": "waiting", "at": now, "ticket": ref, "reason": note})
            continue
        title = item.title if item.title else ref
        restart_kind = "research" if iface.RESEARCH in (item.labels or ()) else "start"
        try:
            unit, note = launch(
                project, claim.repo, claim.number, restart_kind, claim.agent, title, now=now
            )
        except Exception as problem:
            unrecord()
            print(f"{ref}: restart launch failed ({problem}), claim kept", file=out)
            if events is not None:
                note = starve.transient_text(str(problem))
                if note is not None:
                    events.append({"event": "waiting", "at": now, "ticket": ref, "reason": note})
            continue
        print(
            f"{ref}: restarted {unit}{note} with the same agent id"
            f" (restart {len(budgets[key])} of {RESTART_BUDGET} in 24h);"
            " to keep it stopped, use `korapy stop`, never stop the unit directly",
            file=out,
        )
        if events is not None:
            events.append({"event": "restart", "at": now, "ticket": ref, "agent": claim.agent})
        restarted += 1
    return restarted, capped


def give_up(store, claim, tracker, *, observed, restarts, now, out, events=None):
    """Post the give-up label and comment, then release the claim.

    The idempotent label goes first, then the comment: a comment
    failure keeps the claim with the label already in place, so the
    retry cannot duplicate a comment that was never posted, and a
    label failure posts nothing at all. A failed decision write or a
    lost release race keeps the claim for a later pass. With no tracker
    the give-up is deferred, never released blind. When `events` is a
    list, a completed give-up appends its journal entry. One row only;
    the caller decides which rows give up.
    """
    ref = f"{claim.repo}#{claim.number}"
    if tracker is None:
        print(
            f"{ref}: past the restart budget, give-up deferred (no tracker), claim kept", file=out
        )
        return
    try:
        tracker.add_label(claim.repo, claim.number, iface.NEEDS_DECISION)
        tracker.comment(
            claim.repo,
            claim.number,
            give_up_body(claim.repo, claim.number, observed=observed, restarts=restarts),
        )
    except iface.TrackerError as problem:
        print(f"{ref}: give-up write failed ({problem}), claim kept", file=out)
        return
    try:
        store.release(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
    except board.Claimed:
        print(f"{ref}: give-up release raced a re-claim, left held", file=out)
        return
    print(f"{ref}: past the restart budget, gave up and released the claim", file=out)
    if events is not None:
        events.append({"event": "give_up", "at": now, "ticket": ref, "agent": claim.agent})


def give_up_worker(store, claim, tracker, *, outcome, resumes, now, out, events=None) -> bool:
    """Post the worker-failure give-up, then release the claim. True when held for the maintainer.

    The exhausted twin of `give_up` for a worker run that kept failing:
    the idempotent label goes first, then the comment naming the
    terminal outcome and the spent resumes, so a comment failure keeps
    the claim with the label already in place and never duplicates a
    comment that was never posted. A failed decision write, a lost
    release race or a missing tracker keeps the claim for a later pass
    (False), and a completed give-up releases it with a journal entry
    tagged with cause `worker-failed` (True). One row only; the caller
    decides which rows give up.
    """
    ref = f"{claim.repo}#{claim.number}"
    if tracker is None:
        print(
            f"{ref}: past the worker resume budget, give-up deferred (no tracker), claim kept",
            file=out,
        )
        return False
    try:
        tracker.add_label(claim.repo, claim.number, iface.NEEDS_DECISION)
        tracker.comment(
            claim.repo,
            claim.number,
            worker_give_up_body(claim.repo, claim.number, outcome=outcome, resumes=resumes),
        )
    except iface.TrackerError as problem:
        print(f"{ref}: give-up write failed ({problem}), claim kept", file=out)
        return False
    try:
        store.release(claim.repo, claim.number, claim.agent, claim.epoch, now=now)
    except board.Claimed:
        print(f"{ref}: give-up release raced a re-claim, left held", file=out)
        return False
    print(f"{ref}: past the worker resume budget, gave up and released the claim", file=out)
    if events is not None:
        events.append(
            {
                "event": "give_up",
                "at": now,
                "ticket": ref,
                "agent": claim.agent,
                "cause": "worker-failed",
            }
        )
    return True


def production_repo_map(registered, *, git=None, resolved=None):
    """`{short [[repo]] name: tracker repo}` across registered roots.

    The project-less projection of `production_repo_maps` for callers
    with no project to join on: the first project naming a short name
    wins there, by design. Drive's and the rename verb's joins never
    read this projection: they take the per-project maps, so a shared
    short name cannot key one project's ticket under another
    project's tracker repo.
    """
    found = {}
    for shorts in production_repo_maps(registered, git=git, resolved=resolved).values():
        for name, tracker_repo in shorts.items():
            found.setdefault(name, tracker_repo)
    return found


def driven_repos(project, *, resolved=None, git=None):
    """Tracker repos `project` drives: its `[[repo]]` entries, tracker spelling.

    The one resolver for the repositories a project drives: every
    reader in the pass (candidate selection, the launch path, the
    stuck sweep) scopes the project through here, so a store row for
    another project's repository is never a candidate and never
    claimed. Built on the shared `syncli.root_short_map`, the same
    resolver the pass's short-to-tracker map builds from, so the two
    never disagree on a spelling; unlike that map, this keeps each
    root's own entries, so two projects sharing a short name keep
    their own tracker repos instead of the first winner. `resolved`
    maps each registered root to its already-resolved `{name:
    (tracker repo, operators)}` entries: with it the pass shares its
    one resolution instead of resolving again (a root with no entry
    is a SettingsError, never a silent empty set); with none, the
    resolver reads the root through `git` (the origin-lookup seam,
    defaulting to the real runner). A configuration problem raises
    SettingsError, so the pass refuses with exit 4 instead of driving
    against a guess. A root with no entries drives nothing.
    """
    if resolved is not None:
        entries = resolved_entries(resolved, project.root)
        return frozenset(tracker for _name, (tracker, _ops) in entries.items())
    runner = syncli.git if git is None else git
    return frozenset(syncli.root_short_map(project.root, runner).values())


def _local_pairs(mapping):
    """`(short, tracker)` pairs over a flat or per-project mapping. Pure.

    Pairs keep both tracker repos when two projects name the same
    short, which a flat map keyed by the short name cannot hold; the
    review-record spelling reads them through `local_repo`. The flat
    and pairs tail lives in `reviewrecord._pairs`, so the two adapters
    cannot drift apart; a per-project map reaching `local_repo`
    directly is refused there instead of misreading.
    """
    if is_project_maps(mapping):
        return [
            (short, tracker) for shorts in mapping.values() for short, tracker in shorts.items()
        ]
    return reviewrecord._pairs(mapping)


def production_agent_roles(*, now):
    """`{agent id: role}` for visible registry entries that record one.

    Reads only. The claim path consults it to serialize a fix behind a
    reviewer holder; entries without a role read as unknown and never
    block a fix. Raises SettingsError for bad registry settings.
    """
    cfg = registry.config()
    return {
        entry["id"]: entry["role"]
        for entry, _state in registry.visible(now, cfg)
        if entry.get("role")
    }


def production_stuck_project(registered, repo, *, mapping=None, git=None):
    """The registered project name owning tracker repo `repo`, or None.

    The spelling resolves once through `reviewrecord.local_repo` over
    the pass map (the same map the stuck, orphan and finished builders
    join against), so the stop path and the joins never disagree; the
    owner is then the first project whose root feeds that spelling.
    The pass map cannot name the owning root, so the stop path keeps
    its own per-root owner lookup: only an exact tracker-repo feed
    names a project, and a short or otherwise unmapped spelling names
    none, instead of stopping a stranger's units under a guessed
    spelling. A key the map cannot translate falls back to the
    per-root scan, so a tracker repo shadowed out of the pass map by
    an earlier project sharing its short name still stops under its
    unambiguous owner. `mapping` is the pass's one per-project
    short-to-tracker map; with none, the builder resolves its own.
    `git` names the origin-lookup seam for entries without an
    explicit tracker repo; None is the real runner. Pure settings
    reads, no subprocess when every entry names its tracker repo
    explicitly.
    """
    runner = syncli.git if git is None else git
    mapping = _resolved_maps(registered, mapping, runner)
    try:
        short = reviewrecord.local_repo(repo, _local_pairs(mapping))
    except ValueError:
        for project in registered:
            try:
                _local_repo(project.root, repo, git=runner)
            except launch.LaunchError:
                continue
            return project.name
        return None
    for project in registered:
        try:
            root_map = syncli.root_short_map(project.root, runner)
        except settings.SettingsError:
            continue
        if root_map.get(short) == repo:
            return project.name
    return None


def production_stopper(registered, *, mapping=None, git=None):
    """The stuck step's stop seam over `launch.stop` with production I/O.

    Resolves the owning project per ticket over the pass map, then
    stops the ticket's logged live units. Raises UnitsError when a live
    unit of the ticket is left running (`launch.unproven`): the callers
    read a return as "nothing runs any more" and drop the claim or start
    a second worker. Every argument the stop path needs is fixed here; tests inject a fake instead. `mapping` is the
    pass's one per-project short-to-tracker map; with none, each stop
    resolves its own. `git` names the origin-lookup seam; None is the
    real runner.
    """
    runner = syncli.git if git is None else git

    def stop_unit(repo, number):
        name = production_stuck_project(registered, repo, mapping=mapping, git=runner)
        if name is None:
            raise units.UnitsError(f"no registered project feeds tracker repo {repo!r}")
        entry = next(item for item in registered if item.name == name)
        local = _local_repo(entry.root, repo, git=runner)
        tgt = launch.target(entry.root, local)
        stopped = launch.stop(tgt, number, stop_fn=units.systemctl_stop)
        left = launch.unproven(
            tgt, number, list_fn=lambda prefix: units.list_units(prefix, run=units.default_run)
        )
        if left:
            raise units.UnitsError(
                f"stopped {', '.join(stopped) or 'none'};"
                f" live but not proven ours, not stopped: {', '.join(left)}"
            )
        return stopped

    return stop_unit


def _skip_as(gated, kind, reason, code):
    """The skip verdict for a gated row under an effective kind."""
    return Gated(
        project=gated.project,
        repo=gated.repo,
        number=gated.number,
        kind=kind,
        verdict="skip",
        reason=reason,
        code=code,
    )


def _refresh_title(store, gated, *, tracker_factory, operators, now, stale_after, kind=None):
    """The board title to launch under, or the skip row telling why not.

    Refreshes the stale row live first, failing closed when it cannot
    be re-read: a claim path never decides from a stale row. `kind`
    overrides the reported kind for effective-kind rows (a resume that
    restarts reports as a fix).
    """
    title_kind = kind if kind is not None else gated.kind
    fresh, problem = refresh_row(
        store,
        tracker_factory,
        gated.repo,
        gated.number,
        operators=operators,
        now=now,
        stale_after=stale_after,
    )
    if problem is not None:
        return None, _skip_as(gated, title_kind, problem, "claim")
    ref = f"{gated.repo}#{gated.number}"
    title = fresh.title if fresh is not None and fresh.title else ref
    return title, None


def _mint_claim(store, gated, *, host, now, kind=None, hub=None):
    """The fresh id claimed for a gated row, or the skip row telling why not.

    Mints with `mint_agent` and claims it. In hub mode the hub claim
    comes first and the local store adopts the receipt's epoch instead
    of minting, so there is still one minter; a hub conflict skips as
    a lost race naming the holder, and a dead hub skips as hub
    unreachable. A lost local race names the holder; any other refusal
    names itself. When the hub granted first and the local claim then
    loses the race, the just-granted hub row is released best-effort
    with the receipt's agent and epoch, so the next pass cannot fence
    the innocent local holder; a local refusal after a grant releases
    the same way. `kind` overrides the reported kind for
    effective-kind rows.
    """
    title_kind = kind if kind is not None else gated.kind
    ref = f"{gated.repo}#{gated.number}"
    agent = mint_agent(gated.repo, gated.number, host=host, now=now)
    adopted = None
    if hub is not None:
        try:
            receipt = hub.propose(gated.repo, gated.number, agent)
        except HubGone as gone:
            return None, _skip_as(
                gated, title_kind, f"{ref}: hub unreachable, the pass moves on ({gone})", "hub"
            )
        except HubConflict as err:
            holder = err.holder.get("agent", "?")
            return None, _skip_as(
                gated,
                title_kind,
                f"{ref}: race lost to `{holder}`, the pass moves on",
                "claim",
            )
        adopted = receipt.epoch
    try:
        if adopted is None:
            store.claim(gated.repo, gated.number, agent, host, now=now)
        else:
            store.claim(gated.repo, gated.number, agent, host, now=now, epoch=adopted)
    except board.Claimed:
        if hub is not None and adopted is not None:
            try:
                hub.release(gated.repo, gated.number, agent, adopted)
            except (HubGone, HubConflict, HubConfigError):
                pass
        try:
            current, _ = store.item(gated.repo, gated.number, now=now)
        except (board.StoreError, sqlite3.Error) as err:
            return None, _skip_as(gated, title_kind, f"{ref}: claim refused ({err})", "claim")
        seen = current.agent if current is not None else ""
        return None, _skip_as(
            gated, title_kind, f"{ref}: race lost to `{seen}`, the pass moves on", "claim"
        )
    except (board.ExternalItem, board.StoreError, sqlite3.Error) as err:
        if hub is not None and adopted is not None:
            try:
                hub.release(gated.repo, gated.number, agent, adopted)
            except (HubGone, HubConflict, HubConfigError):
                pass
        return None, _skip_as(gated, title_kind, f"{ref}: claim refused ({err})", "claim")
    return agent, None


def _fresh_claim(store, gated, *, tracker_factory, operators, host, now, stale_after, hub=None):
    """The (agent, title) claimed for a gated row, or the skip row telling why not.

    Refreshes the stale row live first (failing closed when it cannot
    be re-read), then mints a fresh id and claims it. A fix round that
    replaces its holder refreshes first, releases, and only then mints,
    so it never claims against its own held row. In hub mode the fresh
    id is proposed to the hub first (see `_mint_claim`).
    """
    title, skipped = _refresh_title(
        store,
        gated,
        tracker_factory=tracker_factory,
        operators=operators,
        now=now,
        stale_after=stale_after,
    )
    if skipped is not None:
        return None, None, skipped
    agent, skipped = _mint_claim(store, gated, host=host, now=now, hub=hub)
    if skipped is not None:
        return None, None, skipped
    return agent, title, None


def _release_own_claim(store, repo, number, agent, *, now, role) -> str:
    """The `; ...` suffix releasing the claim this pass minted.

    A claim minted seconds ago that no launch will use must not strand:
    a claimed row is skipped by the gate until the stuck or orphan
    sweeps reclaim it. Releases only the claim this pass minted (a
    matching agent) through the existing release path, which keeps the
    epoch so the next claim fences correctly. Anything else is kept
    with a suffix saying so: a failed release never raises,
    fail-closed.
    """
    try:
        current = store.claim_of(repo, number)
    except (board.StoreError, sqlite3.Error) as err:
        return f"; {role} release unreadable ({err}), claim kept"
    if current is None:
        return f"; {role} claim already gone, row open for a later pass"
    if current.agent != agent:
        return f"; {role} claim changed under the pass, left held"
    try:
        store.release(repo, number, agent, current.epoch, now=now)
    except board.Claimed:
        return f"; {role} release raced a re-claim, left held"
    except (board.ExternalItem, board.StoreError, sqlite3.Error) as err:
        return f"; {role} release refused ({err}), claim kept"
    return f"; {role} claim released, row open for a later pass"


def _release_reviewer_claim(store, repo, number, agent, *, now) -> str:
    """The `; ...` suffix releasing our reviewer claim after a failed launch.

    A reviewer launch that never started must not strand its claim: the
    stuck sweep would later restart it as a worker under the reviewer
    id. Releases only the claim this pass minted (a matching agent); the
    finished entry behind the review persists, so a later pass schedules
    it again. Anything else is kept with a suffix saying so: a failed
    release never raises, fail-closed.
    """
    return _release_own_claim(store, repo, number, agent, now=now, role=reviewrecord.REVIEWER_ROLE)


def idle_projects(gated_rows, registered):
    """The projects with no startable candidate in the pass, as a set (pure).

    `registered` names every registered project; a project is idle when
    no gated row for it proceeds (every row skips, or it has no row at
    all). The budget gate lends an idle project's unused share to a
    project with something to start, so the pass computes this once per
    pass, after gating and before any launch.
    """
    busy = {row.project for row in gated_rows or () if row.verdict != "skip"}
    return frozenset(name for name in registered or () if name not in busy)


def _start_unit(
    launcher,
    *,
    project,
    repo,
    number,
    kind,
    agent,
    title,
    now,
    author=None,
    idle=(),
    message=None,
    exc_box=None,
):
    """`(unit, note, code, blocked, race)` for one launch-handoff attempt.

    `unit` is None when the launch failed; `note` appends to the gate
    reason, `code` is `""` on success else `"launch"`, `blocked` is
    True only when the service manager was unreachable, and `race` is
    True only when a live unit already holds the ticket (a lost race,
    not a refusal: another party may own the ticket, so the caller
    keeps the claim). The launcher returns the unit name with the
    budget note (empty unless the launch ran at a built-in default
    price), so a started row names its default like a refusal does.
    Every launcher call carries the author (None except for reviewers),
    the pass's idle set and the resume message (None except for a
    failed-worker resume, which names the failure), so the seam stays
    one shape for every kind. `exc_box` is an optional list the
    caught launch exception is appended to: the refused-resume backoff
    reads it to tell a slot refusal (`CapFull`, `HeldError`) from a
    usage error, without changing the five-tuple every caller unpacks.
    """
    try:
        unit, budget_note = launcher(
            project,
            repo,
            number,
            kind,
            agent,
            title,
            now=now,
            author=author,
            idle=idle,
            message=message,
        )
    except units.UnitExists as err:
        if exc_box is not None:
            exc_box.append(err)
        return None, f"race lost, already live ({err})", "launch", False, True
    except units.Unreachable as err:
        if exc_box is not None:
            exc_box.append(err)
        return None, f"not started: {err}", "launch", True, False
    except Exception as err:
        if exc_box is not None:
            exc_box.append(err)
        return None, f"not started: {err}", "launch", False, False
    return unit, f"started {unit}{budget_note}", "", False, False


#: The skip code for a ticket waiting out a refused-resume backoff.
#: Stable: the timeline reads it as a wait and the journal keeps it.
WAITING_CODE = "waiting"


def _repo_projects(driven):
    """`{repo: project}` for the pass's driven map. Pure."""
    found = {}
    for project, repos in (driven or {}).items():
        for repo in repos or ():
            found.setdefault(repo, project)
    return found


def _freed_projects(driven, finished):
    """Projects with a finished ticket this pass, so a slot may be free. Pure.

    `finished` maps `(repo, number)` to the newest finished entry; any
    repo the `driven` map owns names its project. A project with no
    finished ticket frees nothing.
    """
    by_repo = _repo_projects(driven)
    freed = set()
    for repo, _number in finished or {}:
        project = by_repo.get(repo)
        if project:
            freed.add(project)
    return freed


def _waiting_reason(ref, kind, wait_s, detail=""):
    """The skip reason for a ticket waiting out its backoff. Pure."""
    span = needsyou.format_span(wait_s)
    if detail:
        return f"{ref}: waiting for a slot ({kind}), next try in {span}: {detail}"
    return f"{ref}: waiting for a slot ({kind}), next try in {span}"


def _note_refusal(saved, repo, number, err_text, *, now, max_s, path, trouble):
    """`(map, kind, logged)` after a refused launch. Impure only in print/save.

    Records the refusal, persists when `path` is set (warning and
    continuing when the file is unwritable), and prints the full
    reason to `trouble` only for the streak's first refusal, so the
    log says why once and again only when the kind changes. Repeats
    stay quiet.
    """
    updated, logged = record_refusal_with_logged(
        saved, repo, number, err_text, now=now, max_s=max_s
    )
    entry = updated.get((repo, number), {})
    kind = entry.get("kind", starve.FALLBACK_REFUSED_KIND)
    if logged and trouble is not None:
        print(
            f"korapy drive: {repo}#{number}: waiting for a slot ({kind}): {err_text}", file=trouble
        )
    if path is not None:
        try:
            save_refused_resumes(path, updated)
        except OSError as problem:
            if trouble is not None:
                print(
                    f"korapy drive: cannot save the refused-resume state: {problem}", file=trouble
                )
    return updated, kind, logged


def _clear_refused(saved, repo, number, *, path, trouble):
    """The backoff map after the ticket launches. Impure only in save.

    A launch that starts clears the streak, so the next refusal
    starts over instead of inheriting the old wait. Persists when
    `path` is set, warning and continuing when unwritable.
    """
    if (repo, number) not in (saved or {}):
        return saved
    cleared = drop_refusal(saved, repo, number)
    if path is not None:
        try:
            save_refused_resumes(path, cleared)
        except OSError as problem:
            if trouble is not None:
                print(
                    f"korapy drive: cannot save the refused-resume state: {problem}", file=trouble
                )
    return cleared


def _backoff_skip(gated, kind, wait_s, detail=""):
    """The waiting skip for a ticket inside its backoff. Pure."""
    ref = f"{gated.repo}#{gated.number}"
    return Gated(
        project=gated.project,
        repo=gated.repo,
        number=gated.number,
        kind=gated.kind,
        verdict="skip",
        reason=f"{gated.reason}; {_waiting_reason(ref, kind, wait_s, detail)}",
        code=WAITING_CODE,
    )


def _claim_and_launch(
    store,
    gated_rows,
    *,
    tracker_factory,
    operators,
    launcher,
    host,
    now,
    stale_after,
    start_budget=None,
    day_cap=None,
    released=None,
    finished=None,
    agent_states=None,
    agent_tickets=None,
    live_units=None,
    restarts_path=None,
    agent_roles=None,
    out=None,
    err=None,
    events=None,
    day_units=None,
    hub=None,
    driven,
    area_rows=None,
    area_configs=None,
    area_errors=None,
    milestone_projects=None,
    idle=(),
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    push_notices=None,
    push_notice_state_path=None,
    resume_worktree_of=None,
    resume_git_run=None,
    review_tip_of=None,
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
):
    """Claim each proceeding candidate, launch each claim.

    `idle` names the projects with no startable candidate in the pass
    (from `idle_projects`, computed after gating): every launch carries
    it, so the budget gate can lend their unused share.

    Returns (rows, started, blocked, launched): the verdict rows to
    print, the start launches, whether a launch failed because the
    service manager was unreachable, and the (project, repo, number) of
    every row the launcher actually launched. `start` claims a fresh id
    with `mint_agent` and launches a worker, and `research` claims a
    fresh id the same way and launches with the research prompt;
    `review` takes over the
    finished worker's claim (release, then a fresh reviewer id) and
    launches a reviewer with the pre-takeover worker id
    as its author, releasing the claim again when the launch never
    starts so the stuck sweep cannot restart it as a worker; `resume`
    reuses the holder's claim (refreshed, so
    the stuck sweep defers to it) and relaunches its session; `fix`
    resumes when the holder is still usable and otherwise releases and
    reclaims before restarting on the same branch, which the launch
    path reuses. A fix or resume behind a reviewer holder waits: when the
    current holder's role (from `agent_roles`, resolved to its
    registry entry by ticket through the one resolver) is a reviewer,
    the row is skipped with the claim kept, and the fix is scheduled
    on a later pass after the reviewer finishes and is released. A fresh
    fix round first gates on the restart budget:
    past the budget the row routes to the give-up path exactly as the
    stuck sweep does (decision writes through `tracker_factory`, then
    release; a failed write or a missing tracker keeps the claim). A
    fresh fix round that fits the budget persists one stamp before it
    releases, reclaims or launches anything, exactly as the stuck
    sweep does: a stamp the pass cannot persist skips the row with
    the claim kept and never launches, and a release, reclaim or
    launch failure rolls the stamp back, so only launches consume the
    budget. A resume reuses the session and never touches either
    budget. `restarts_path` persists those stamps (in memory when
    None); `out`, `err` and `events` carry the give-up lines,
    budget warnings and journal entries. Every start and skip lands in
    `events` as it is decided (the pass hands a write-through list, so
    a later crash keeps them). When `day_units` is set, each fresh
    launch that spends the day budget takes its unit just before it
    runs and gives it back when the launch fails; with none the local
    `start_budget` alone is spent, exactly as before. A lost race (exit 2 from the
    store) becomes a skip naming the holder and the pass moves on; a
    launch through `launcher` appends the unit or the failure to the
    row's reason. A failed fresh `start` launch releases the fresh
    claim in the same pass (except a lost race to a live unit, which
    keeps it) and appends the release to the row's reason, so the
    ticket is pickable again with the epoch kept. `released`
    ({(repo, number): worker id} captured
    this pass before any reviewer takes over) and `finished` (the
    newest finished entry per ticket)
    feed the reviewer author. With no `launcher` the pass stops after
    claiming and records that, releasing a reviewer claim again like a
    failed launch, so no row counts as launched. The day
    cap counts only fresh `start` and `research` launches. A `resume`
    reuses the holder's claim, a `fix` sends back work already in
    flight, a `review` follows a finished worker, and a stuck restart
    reuses its agent id: all four stay exempt. When `start_budget`
    is not None, at most that many fresh launches run;
    further ones become `cap` skips naming `day_cap`, and each launch
    spends one from the local budget. In hub mode (`hub` given) every
    fresh claim is proposed to the hub first and the local store
    adopts the receipt's epoch; a dead hub skips every claim-needing
    row with code `"hub"` while resumes proceed on their local claims.
    `driven` ({project name: tracker repos it drives}, through the one
    `driven_repos` resolver; required, and an empty mapping drives
    nothing) is the second safety net behind the candidate filter: a
    proceeding row for a repo its project does not drive raises
    `ForeignRepoError` (exit 4, naming the repo) instead of claiming
    or starting, in case a future caller bypasses the filter.
    `area_rows` ({(project, repo, number): row} over the pass rows
    snapshot) and `area_configs` ({project: (prefix,
    hold_until_merged, fail_open, cap, caps)} through `area_configs_for`)
    re-run the area limit for each proceeding start immediately before
    its fresh claim (before any hub proposal), with the tickets this
    pass already claimed added as synthetic same-project holders: the
    start past the limit refuses with code `area` and its claim is
    never minted. A start a higher-priority limit waiter outranks
    drains behind it with the drain reason instead. A project with an
    `area_errors` entry refuses every start the same way, failing
    closed. `milestone_projects` names the projects whose rebuilt
    refusal reasons carry the milestone suffix, exactly as the gate
    phase words them. A synthetic holder
    is dropped when its launch fails and its fresh claim is released (a
    lost race keeps both). Research rows bypass the re-check like they
    bypass the gate, and a gated start missing from the snapshot
    refuses fail-closed instead of claiming blind. With none the loop
    claims as before. A launch refused for a slot (`CapFull`) or a
    hold (`HeldError`) records the refusal reason and time per ticket
    (`refused_resumes`, or the `refused_state_path` file loaded and
    reset against the pass's finished entries when no map is threaded):
    retries back off, waiting longer after each same-kind refusal up
    to `refused_backoff_max_s` (default 15 minutes, 0 disables), and
    reset when a slot frees (a finished ticket of the same project)
    or the kind changes. While waiting the row skips with code
    `"waiting"` (`waiting for a slot (kind)`), and the full reason
    prints once per streak, again only when the kind changes. A
    launch that starts clears the ticket's streak.
    """
    started = 0
    blocked = False
    launched: set = set()

    class _DecidedRows(list):
        """Verdict rows that journal themselves as decided. Internal.

        Every append lands a `start` event (a proceeded row already in
        `launched`) or a `skip` event (anything else, with the row's
        own code and reason) in the pass journal, exactly as the old
        end-of-pass loop journaled them. Success paths add to
        `launched` before appending, so the entry classifies
        correctly. With `events` None appending is a plain append;
        with the pass's write-through list each entry hits the file at
        once, so a later crash keeps it.
        """

        def append(self, row):
            super().append(row)
            if events is None:
                return
            ref = f"{row.repo}#{row.number}"
            if row.verdict != "skip" and (row.project, row.repo, row.number) in launched:
                events.append(
                    {
                        "event": "start",
                        "at": now,
                        "project": row.project,
                        "ticket": ref,
                        "kind": row.kind,
                        "reason": row.reason,
                    }
                )
            else:
                events.append(
                    {
                        "event": "skip",
                        "at": now,
                        "project": row.project,
                        "ticket": ref,
                        "code": row.code,
                        "reason": row.reason,
                    }
                )

    rows: list = _DecidedRows()
    claimed_areas: list = []
    drain_waiters: dict = {}
    if driven is None:
        driven = {}
    budgets = load_restarts(restarts_path) if restarts_path is not None else {}
    resume_max = worker_resume_max if worker_resume_max is not None else DEFAULT_WORKER_RESUME_MAX
    resume_backoff = (
        worker_resume_backoff_s
        if worker_resume_backoff_s is not None
        else DEFAULT_WORKER_RESUME_BACKOFF_S
    )
    if worker_resume_state_path is not None:
        resumes = prune_worker_resumes(load_worker_resumes(worker_resume_state_path), finished)
    else:
        resumes = dict(worker_resumes or {})
    refused_max = (
        refused_backoff_max_s
        if refused_backoff_max_s is not None
        else DEFAULT_REFUSED_BACKOFF_MAX_S
    )
    if refused_state_path is not None:
        refused = load_refused_resumes(refused_state_path)
    else:
        refused = dict(refused_resumes or {})
    _freed = _freed_projects(driven, finished)
    if _freed:
        _by_repo = _repo_projects(driven)
        _projects_for = {key: _by_repo.get(key[0]) for key in refused}
        _reset = reset_refusals_on_free(refused, _projects_for, _freed)
        if _reset != refused:
            refused = _reset
            if refused_state_path is not None:
                try:
                    save_refused_resumes(refused_state_path, refused)
                except OSError as problem:
                    _early_trouble = err if err is not None else io.StringIO()
                    print(
                        f"korapy drive: cannot save the refused-resume state: {problem}",
                        file=_early_trouble,
                    )
    if push_notice_state_path is not None:
        notices = drivestate.load_push_notices(push_notice_state_path)
    else:
        notices = dict(push_notices or {})
    if notices:
        # A released claim ends the episode: prune markers no claim
        # holds, so the next round on that ticket notifies anew. An
        # unreadable store keeps every marker, so a read failure never
        # spends a notice the worker already had.
        try:
            live = [key for key in notices if store.claim_of(*key) is not None]
        except (board.ExternalItem, board.StoreError, sqlite3.Error):
            live = list(notices)
        notices = prune_push_notices(notices, live)
    stream = out if out is not None else io.StringIO()
    trouble = err if err is not None else io.StringIO()
    for gated in gated_rows:
        if gated.verdict == "skip":
            rows.append(gated)
            continue
        ref = f"{gated.repo}#{gated.number}"
        key = (gated.repo, gated.number)
        allowed = driven.get(gated.project)
        if allowed is None or gated.repo not in allowed:
            raise ForeignRepoError(
                f"project {gated.project!r} does not drive repository "
                f"{gated.repo!r} ({ref}): refusing to start"
            )
        if gated.kind == "review":
            author = (released or {}).get(key)
            if author is None:
                newest = (finished or {}).get(key)
                author = _finished_agent(newest)
            if not author:
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{ref}: finished worker id lost, review skipped",
                        code="claim",
                    )
                )
                continue
            try:
                taking = store.claim_of(gated.repo, gated.number)
            except (board.StoreError, sqlite3.Error) as err:
                rows.append(
                    _skip_as(
                        gated, "review", f"{ref}: claim unreadable, review refused ({err})", "claim"
                    )
                )
                continue
            holder_now = taking.agent if taking is not None else ""
            holder_epoch = taking.epoch if taking is not None else 0
            if holder_now and holder_now != author:
                rows.append(
                    _skip_as(
                        gated, "review", f"{ref}: claim changed under the pass, left held", "claim"
                    )
                )
                continue
            if holder_now and launcher is None:
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{gated.reason}; launch skipped (no launcher); worker claim kept",
                        code="launch",
                    )
                )
                continue
            title, skipped = _refresh_title(
                store,
                gated,
                tracker_factory=tracker_factory,
                operators=operators,
                now=now,
                stale_after=stale_after,
            )
            if skipped is not None:
                rows.append(skipped)
                continue
            if review_tip_of is not None:
                try:
                    tip, base = review_tip_of(gated.repo, gated.number, title)
                except Exception:
                    tip, base = "", ""
                cause = review_commit_cause(tip, base)
                if cause is not None:
                    if taking is not None:
                        claimed_at = taking.claimed_at
                        age = (
                            now - claimed_at
                            if isinstance(claimed_at, (int, float))
                            and not isinstance(claimed_at, bool)
                            else None
                        )
                        reason = (
                            f"{ref}: waiting: worker has not committed ({cause}), "
                            f"claimed {needsyou.format_span(age)} ago; "
                            "worker claim kept"
                        )
                    else:
                        reason = (
                            f"{ref}: waiting: worker has not committed ({cause}); review refused"
                        )
                    rows.append(_skip_as(gated, "review", reason, "claim"))
                    continue
            planned = refused_plan(refused, gated.repo, gated.number, now=now, max_s=refused_max)
            if planned[0] == "wait":
                _, wait_s, kind, why = planned
                rows.append(_backoff_skip(gated, kind, wait_s, why))
                continue
            if holder_now:
                try:
                    store.release(gated.repo, gated.number, holder_now, holder_epoch, now=now)
                except board.Claimed:
                    rows.append(
                        _skip_as(
                            gated,
                            "review",
                            f"{ref}: reviewer takeover raced a re-claim, left held",
                            "claim",
                        )
                    )
                    continue
                except (board.ExternalItem, board.StoreError, sqlite3.Error) as err:
                    rows.append(
                        _skip_as(
                            gated,
                            "review",
                            f"{ref}: reviewer takeover refused ({err}), left held",
                            "claim",
                        )
                    )
                    continue
                if events is not None:
                    events.append(
                        {
                            "event": "release",
                            "at": now,
                            "ticket": ref,
                            "agent": holder_now,
                            "cause": "takeover",
                        }
                    )
            agent, skipped = _mint_claim(store, gated, host=host, now=now, hub=hub)
            if skipped is not None:
                rows.append(skipped)
                continue
            if launcher is None:
                suffix = _release_reviewer_claim(store, gated.repo, gated.number, agent, now=now)
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{gated.reason}; launch skipped (no launcher){suffix}",
                        code="launch",
                    )
                )
                continue
            exc_box: list = []
            unit, note, code, unreachable, _ = _start_unit(
                launcher,
                project=gated.project,
                repo=gated.repo,
                number=gated.number,
                kind="review",
                agent=agent,
                title=title,
                now=now,
                author=author,
                idle=idle,
                exc_box=exc_box,
            )
            blocked = blocked or unreachable
            if unit is None:
                suffix = _release_reviewer_claim(store, gated.repo, gated.number, agent, now=now)
                exc = exc_box[0] if exc_box else None
                if not unreachable and isinstance(exc, (launch.CapFull, launch.HeldError)):
                    refused, kind, _logged = _note_refusal(
                        refused,
                        gated.repo,
                        gated.number,
                        f"{exc}",
                        now=now,
                        max_s=refused_max,
                        path=refused_state_path,
                        trouble=trouble,
                    )
                    entry = refused.get((gated.repo, gated.number), {})
                    wait_s = max(0.0, entry.get("next_at", now) - now)
                    why = entry.get("reason", "")
                    detail = "; ".join(part for part in (why, suffix.strip("; ")) if part)
                    rows.append(_backoff_skip(gated, kind, wait_s, detail))
                    continue
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{gated.reason}; {note}{suffix}",
                        code=code,
                    )
                )
                continue
            refused = _clear_refused(
                refused, gated.repo, gated.number, path=refused_state_path, trouble=trouble
            )
            launched.add((gated.project, gated.repo, gated.number))
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=gated.kind,
                    verdict=gated.kind,
                    reason=f"{gated.reason}; {note}",
                    code="",
                )
            )
            started += 1
            continue
        if gated.kind in ("resume", "fix"):
            try:
                claim = store.claim_of(gated.repo, gated.number)
            except (board.StoreError, sqlite3.Error) as err:
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{ref}: claim unreadable, fix refused ({err})",
                        code="claim",
                    )
                )
                continue
            holder = claim.agent if claim is not None else ""
            if not holder or not is_managed_agent(holder):
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{ref}: claim changed under the pass, left held",
                        code="claim",
                    )
                )
                continue
            if (
                holder_role(
                    holder,
                    gated.repo,
                    gated.number,
                    agent_states=agent_states,
                    agent_tickets=agent_tickets,
                    agent_roles=agent_roles,
                )
                == reviewrecord.REVIEWER_ROLE
            ):
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=(
                            f"{ref}: reviewer `{holder}` still holds the claim, "
                            "fix waits for release"
                        ),
                        code="claim",
                    )
                )
                continue
            failure = (
                failed_worker_outcome(holder, gated.repo, gated.number, finished)
                if gated.kind == "resume"
                else None
            )
            message = None
            if failure is not None:
                planned = worker_resume_plan(
                    resumes,
                    gated.repo,
                    gated.number,
                    holder,
                    now=now,
                    resume_max=resume_max,
                    backoff_s=resume_backoff,
                )
                if planned[0] == "wait":
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind="resume",
                            verdict="skip",
                            reason=f"{ref}: resume raced the backoff, left held",
                            code="worker-retry",
                        )
                    )
                    continue
                if planned[0] == "exhausted":
                    _, spent = planned
                    tracker = None
                    if tracker_factory is not None:
                        try:
                            tracker = tracker_factory(gated.repo)
                        except KeyError:
                            tracker = None
                    if give_up_worker(
                        store,
                        claim,
                        tracker,
                        outcome=failure,
                        resumes=spent,
                        now=now,
                        out=stream,
                        events=events,
                    ):
                        reason = f"{gated.reason}; gave up and released the claim"
                    else:
                        reason = f"{gated.reason}; give-up deferred, claim kept"
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind="resume",
                            verdict="skip",
                            reason=reason,
                            code="claim",
                        )
                    )
                    continue
                message = worker_resume_message(gated.repo, gated.number, failure)
                mode = "resume"
                effective = "resume"
            else:
                mode = fix_mode(
                    holder,
                    repo=gated.repo,
                    number=gated.number,
                    agent_states=agent_states,
                    live_units=live_units,
                    agent_tickets=agent_tickets,
                )
                effective = "resume" if mode == "resume" else "fix"
            backoff = refused_plan(refused, gated.repo, gated.number, now=now, max_s=refused_max)
            if backoff[0] == "wait":
                _, wait_s, kind, why = backoff
                rows.append(_backoff_skip(gated, kind, wait_s, why))
                continue
            key = f"{gated.repo}#{gated.number}"
            stamps = budgets.get(key, [])
            unrecord = None
            pending_resume = None
            notice_message = None
            notice_ahead = None
            if mode == "resume":
                try:
                    store.refresh_claim(gated.repo, gated.number, holder, claim.epoch, now=now)
                except board.Claimed:
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind=effective,
                            verdict="skip",
                            reason=f"{ref}: resume raced a re-claim, left held",
                            code="claim",
                        )
                    )
                    continue
                except (board.ExternalItem, board.StoreError, sqlite3.Error) as err:
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind=effective,
                            verdict="skip",
                            reason=f"{ref}: resume claim refused ({err}), left held",
                            code="claim",
                        )
                    )
                    continue
                try:
                    current, _ = store.item(gated.repo, gated.number, now=now)
                except (board.StoreError, sqlite3.Error):
                    current = None
                title = current.title if current is not None and current.title else ref
                agent = holder
                workdir = None
                if resume_worktree_of is not None:
                    try:
                        workdir = resume_worktree_of(gated.repo, gated.number, title)
                    except Exception:
                        workdir = None
                files, lines = (None, None)
                if workdir is not None:
                    files, lines = worktree_status_counts(workdir, run=resume_git_run)
                if workdir is not None:
                    last = UNPUSHED_NOTICE if (gated.repo, gated.number) in notices else ""
                    ahead = unpushed_ahead(workdir, run=resume_git_run)
                    notice_ahead = ahead
                    if needs_push_notice(ahead, last):
                        notice_message = push_notice_message(
                            gated.repo, gated.number, ahead, bool(files or 0)
                        )
                if notice_message is not None:
                    message = notice_message
                if failure is not None:
                    # Stashed, never persisted here: the record and the
                    # journal event land only after `_start_unit`
                    # returns a unit below, so a refused launch (quota,
                    # a race, a launch error) spends no retry and
                    # journals no phantom resume.
                    if notice_message is not None:
                        # The free push notice spends no retry: the
                        # marker lands only after `_start_unit`
                        # returns a unit below.
                        pending_resume = None
                    else:
                        pending_resume = {
                            "recorded": record_worker_resume(
                                resumes, gated.repo, gated.number, holder, now=now
                            ),
                            "event": {
                                "event": "worker-resume",
                                "at": now,
                                "ticket": ref,
                                "agent": holder,
                                "outcome": failure,
                                "files": files,
                                "lines": lines,
                            },
                        }
            else:
                if not restart_allowed(stamps, now=now):
                    tracker = None
                    if tracker_factory is not None:
                        try:
                            tracker = tracker_factory(gated.repo)
                        except KeyError:
                            print(
                                f"{ref}: no tracker for this repo, give-up deferred, claim kept",
                                file=stream,
                            )
                            rows.append(
                                Gated(
                                    project=gated.project,
                                    repo=gated.repo,
                                    number=gated.number,
                                    kind=effective,
                                    verdict="skip",
                                    reason=(
                                        f"{ref}: no tracker for this repo, "
                                        "give-up deferred, claim kept"
                                    ),
                                    code="claim",
                                )
                            )
                            continue
                    give_up(
                        store,
                        claim,
                        tracker,
                        observed="fix round found no usable holder",
                        restarts=len(prune_restarts(stamps, now=now)),
                        now=now,
                        out=stream,
                        events=events,
                    )
                    try:
                        current = store.claim_of(gated.repo, gated.number)
                    except (board.StoreError, sqlite3.Error):
                        current = claim
                    if current is None:
                        reason = f"{ref}: past the restart budget, gave up and released the claim"
                    else:
                        reason = f"{ref}: past the restart budget, give-up deferred, claim kept"
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind=effective,
                            verdict="skip",
                            reason=reason,
                            code="claim",
                        )
                    )
                    continue
                title, skipped = _refresh_title(
                    store,
                    gated,
                    tracker_factory=tracker_factory,
                    operators=operators,
                    now=now,
                    stale_after=stale_after,
                    kind=effective,
                )
                if skipped is not None:
                    rows.append(skipped)
                    continue
                if resume_worktree_of is not None:
                    try:
                        fix_workdir = resume_worktree_of(gated.repo, gated.number, title)
                    except Exception:
                        fix_workdir = None
                    if fix_workdir is not None:
                        last = UNPUSHED_NOTICE if (gated.repo, gated.number) in notices else ""
                        ahead = unpushed_ahead(fix_workdir, run=resume_git_run)
                        notice_ahead = ahead
                        if needs_push_notice(ahead, last):
                            fix_files, _ = worktree_status_counts(fix_workdir, run=resume_git_run)
                            notice_message = push_notice_message(
                                gated.repo, gated.number, ahead, bool(fix_files or 0)
                            )
                if notice_message is not None:
                    message = notice_message
                if notice_message is not None:
                    # The free push notice spends no budget: skip the
                    # stamp and its save, so `unrecord` below restores
                    # nothing.
                    def unrecord():
                        return
                else:
                    had = key in budgets
                    stamped = record_restart(stamps, now=now)
                    budgets[key] = stamped
                    if restarts_path is not None:
                        try:
                            save_restarts(restarts_path, budgets)
                        except OSError as problem:
                            if had:
                                budgets[key] = stamps
                            else:
                                budgets.pop(key, None)
                            print(
                                f"korapy drive: cannot save the restart budget: {problem}",
                                file=trouble,
                            )
                            rows.append(
                                Gated(
                                    project=gated.project,
                                    repo=gated.repo,
                                    number=gated.number,
                                    kind=effective,
                                    verdict="skip",
                                    reason=f"{ref}: restart budget save failed ({problem}), claim kept",
                                    code="claim",
                                )
                            )
                            continue

                    def unrecord():
                        if had:
                            budgets[key] = stamps
                        else:
                            budgets.pop(key, None)
                        if restarts_path is None:
                            return
                        try:
                            save_restarts(restarts_path, budgets)
                        except OSError as problem:
                            print(
                                f"korapy drive: cannot save the restart budget: {problem}",
                                file=trouble,
                            )
                            budgets[key] = stamped

                try:
                    store.release(gated.repo, gated.number, holder, claim.epoch, now=now)
                except board.Claimed:
                    unrecord()
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind=effective,
                            verdict="skip",
                            reason=f"{ref}: fix release raced a re-claim, left held",
                            code="claim",
                        )
                    )
                    continue
                except (board.ExternalItem, board.StoreError, sqlite3.Error) as err:
                    unrecord()
                    rows.append(
                        Gated(
                            project=gated.project,
                            repo=gated.repo,
                            number=gated.number,
                            kind=effective,
                            verdict="skip",
                            reason=f"{ref}: fix release refused ({err}), left held",
                            code="claim",
                        )
                    )
                    continue
                agent, skipped = _mint_claim(
                    store, gated, host=host, now=now, kind=effective, hub=hub
                )
                if skipped is not None:
                    unrecord()
                    rows.append(skipped)
                    continue
            if launcher is None:
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=effective,
                        verdict=effective,
                        reason=f"{gated.reason}; launch skipped (no launcher)",
                        code="",
                    )
                )
                continue
            exc_box = []
            unit, note, code, unreachable, race = _start_unit(
                launcher,
                project=gated.project,
                repo=gated.repo,
                number=gated.number,
                kind=effective,
                agent=agent,
                title=title,
                now=now,
                idle=idle,
                message=message,
                exc_box=exc_box,
            )
            blocked = blocked or unreachable
            if unit is None:
                suffix = ""
                if unrecord is not None:
                    # A fix round minted a fresh claim above: a refusal
                    # after it (admission, quota, a launch error)
                    # releases the fresh claim in the same pass, like a
                    # fresh start claim, so the ticket is pickable again
                    # with the epoch kept. A lost race keeps it: a live
                    # unit may own the ticket. A resume failure mints
                    # nothing, so its claim stays held.
                    unrecord()
                    if not race:
                        suffix = _release_own_claim(
                            store, gated.repo, gated.number, agent, now=now, role="fresh"
                        )
                exc = exc_box[0] if exc_box else None
                if (
                    not race
                    and not unreachable
                    and isinstance(exc, (launch.CapFull, launch.HeldError))
                ):
                    refused, kind, _logged = _note_refusal(
                        refused,
                        gated.repo,
                        gated.number,
                        f"{exc}",
                        now=now,
                        max_s=refused_max,
                        path=refused_state_path,
                        trouble=trouble,
                    )
                    entry = refused.get((gated.repo, gated.number), {})
                    wait_s = max(0.0, entry.get("next_at", now) - now)
                    why = entry.get("reason", "")
                    detail = "; ".join(part for part in (why, suffix.strip("; ")) if part)
                    rows.append(_backoff_skip(gated, kind, wait_s, detail))
                    continue
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=effective,
                        verdict="skip",
                        reason=f"{gated.reason}; {note}{suffix}",
                        code=code,
                    )
                )
                continue
            refused = _clear_refused(
                refused, gated.repo, gated.number, path=refused_state_path, trouble=trouble
            )
            if pending_resume is not None:
                recorded = pending_resume["recorded"]
                if worker_resume_state_path is not None:
                    try:
                        save_worker_resumes(worker_resume_state_path, recorded)
                    except OSError as problem:
                        print(
                            f"korapy drive: cannot save the worker resume state: {problem}",
                            file=trouble,
                        )
                resumes = recorded
                if events is not None:
                    events.append(pending_resume["event"])
            updated = notices
            if notice_message is not None:
                # The worker had its free notice: record the marker so
                # the next resume with the same state counts.
                updated = record_push_notice(
                    notices, gated.repo, gated.number, now=now, ahead=notice_ahead
                )
            elif isinstance(notice_ahead, int) and not isinstance(notice_ahead, bool):
                if notice_ahead > 0:
                    # A counted resume that still sees ahead work
                    # refreshes the marker instead of spending it, so
                    # later resumes keep counting until the tree is clean.
                    updated = record_push_notice(
                        notices, gated.repo, gated.number, now=now, ahead=notice_ahead
                    )
                else:
                    # A clean tree clears the marker, so a later
                    # unpushed episode notifies anew.
                    updated = drop_push_notice(notices, gated.repo, gated.number)
            if updated != notices:
                notices = updated
                if push_notice_state_path is not None:
                    try:
                        drivestate.save_push_notices(push_notice_state_path, notices)
                    except OSError as problem:
                        print(
                            f"korapy drive: cannot save the push notices: {problem}",
                            file=trouble,
                        )
            launched.add((gated.project, gated.repo, gated.number))
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=effective,
                    verdict=effective,
                    reason=f"{gated.reason}; {note}",
                    code="",
                )
            )
            if effective == "fix":
                started += 1
            continue
        if start_budget is not None and start_budget <= 0:
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=gated.kind,
                    verdict="skip",
                    reason=f"{ref}: day cap reached {cap_label(day_cap)}, not started",
                    code=DAY_CAP_CODE,
                )
            )
            continue
        prefix, hold_until_merged, fail_open, area_cap, area_caps = (area_configs or {}).get(
            gated.project, ("", True, False, 1, {})
        )
        if gated.kind == "start" and (area_errors or {}).get(gated.project) is not None:
            reason = f"{ref}: area configuration invalid, start refused"
            if gated.project in (milestone_projects or ()) and area_rows is not None:
                row_now = area_rows.get((gated.project, gated.repo, gated.number))
                if row_now is not None:
                    reason += milestone_suffix(row_now)
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=gated.kind,
                    verdict="skip",
                    reason=reason,
                    code="area",
                )
            )
            continue
        if gated.kind == "start" and prefix and area_rows is not None:
            candidate_row = area_rows.get((gated.project, gated.repo, gated.number))
            if candidate_row is None:
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=f"{ref}: area rows changed under the pass, start refused",
                        code="area",
                    )
                )
                continue
            holders = [
                holder_row
                for (holder_project, _, _), holder_row in area_rows.items()
                if holder_project == gated.project
            ]
            holders.extend(
                synthetic
                for synthetic_project, synthetic in claimed_areas
                if synthetic_project == gated.project
            )
            claim_keys = {
                (repo, number)
                for (holder_project, repo, number), holder_row in (area_rows or {}).items()
                if holder_project == gated.project
                and getattr(holder_row, "claimed_at", None) is not None
            }
            claim_keys.update((row.repo, row.number) for _, row in claimed_areas)
            live_holder_keys = set(live_units or ())
            refusal = area_refusal(
                candidate_row,
                holders,
                prefix=prefix,
                hold_until_merged=hold_until_merged,
                fail_open=fail_open,
                area_cap=area_cap,
                area_caps=area_caps,
                claims_by_key=claim_keys,
                live_keys=live_holder_keys,
            )
            if gated.project not in drain_waiters:
                project_rows = {
                    (repo, number): holder_row
                    for (holder_project, repo, number), holder_row in area_rows.items()
                    if holder_project == gated.project
                }
                drain_waiters[gated.project] = area_waiters(
                    gated.project,
                    gated_rows,
                    project_rows,
                    [
                        holder_row
                        for (holder_project, _, _), holder_row in area_rows.items()
                        if holder_project == gated.project
                    ],
                    prefix=prefix,
                    hold_until_merged=hold_until_merged,
                    fail_open=fail_open,
                    area_cap=area_cap,
                    area_caps=area_caps,
                    claims_by_key=claim_keys,
                    live_keys=live_holder_keys,
                )
            drained = drain_refusal(candidate_row, drain_waiters[gated.project], prefix=prefix)
            if drained is not None:
                refusal = drained
            if refusal is not None:
                if gated.project in (milestone_projects or ()):
                    refusal += milestone_suffix(candidate_row)
                rows.append(
                    Gated(
                        project=gated.project,
                        repo=gated.repo,
                        number=gated.number,
                        kind=gated.kind,
                        verdict="skip",
                        reason=refusal,
                        code="area",
                    )
                )
                continue
        backoff = refused_plan(refused, gated.repo, gated.number, now=now, max_s=refused_max)
        if backoff[0] == "wait":
            _, wait_s, kind, why = backoff
            rows.append(_backoff_skip(gated, kind, wait_s, why))
            continue
        agent, title, skipped = _fresh_claim(
            store,
            gated,
            tracker_factory=tracker_factory,
            operators=operators,
            host=host,
            now=now,
            stale_after=stale_after,
            hub=hub,
        )
        if skipped is not None:
            rows.append(skipped)
            continue
        base = (area_rows or {}).get((gated.project, gated.repo, gated.number))
        synthetic = None
        if base is not None and prefix:
            synthetic = (gated.project, replace(base, agent=agent, pulls=()))
            claimed_areas.append(synthetic)
        if launcher is None:
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=gated.kind,
                    verdict=gated.verdict,
                    reason=f"{gated.reason}; launch skipped (no launcher)",
                    code=gated.code,
                )
            )
            continue
        if day_units is not None:
            day_units.take()
        exc_box = []
        unit, note, code, unreachable, race = _start_unit(
            launcher,
            project=gated.project,
            repo=gated.repo,
            number=gated.number,
            kind=gated.kind,
            agent=agent,
            title=title,
            now=now,
            idle=idle,
            exc_box=exc_box,
        )
        blocked = blocked or unreachable
        if unit is None:
            if day_units is not None:
                day_units.give_back()
            # A refusal after the claim (admission, quota, a launch
            # error) releases the fresh claim in the same pass, so the
            # ticket is pickable again; the release keeps the epoch so
            # the next claim fences correctly. A lost race keeps it: a
            # live unit may own the ticket.
            suffix = (
                ""
                if race
                else _release_own_claim(
                    store, gated.repo, gated.number, agent, now=now, role="fresh"
                )
            )
            exc = exc_box[0] if exc_box else None
            if not race and not unreachable and isinstance(exc, (launch.CapFull, launch.HeldError)):
                refused, kind, _logged = _note_refusal(
                    refused,
                    gated.repo,
                    gated.number,
                    f"{exc}",
                    now=now,
                    max_s=refused_max,
                    path=refused_state_path,
                    trouble=trouble,
                )
                entry = refused.get((gated.repo, gated.number), {})
                wait_s = max(0.0, entry.get("next_at", now) - now)
                why = entry.get("reason", "")
                detail = "; ".join(part for part in (why, suffix.strip("; ")) if part)
                rows.append(_backoff_skip(gated, kind, wait_s, detail))
                continue
            if not race and synthetic is not None:
                try:
                    current = store.claim_of(gated.repo, gated.number)
                except (board.StoreError, sqlite3.Error):
                    kept = True
                else:
                    kept = current is not None
                    if kept and current.agent != agent and synthetic in claimed_areas:
                        index = claimed_areas.index(synthetic)
                        claimed_areas[index] = (
                            synthetic[0],
                            replace(synthetic[1], agent=current.agent),
                        )
                if not kept and synthetic in claimed_areas:
                    claimed_areas.remove(synthetic)
            rows.append(
                Gated(
                    project=gated.project,
                    repo=gated.repo,
                    number=gated.number,
                    kind=gated.kind,
                    verdict="skip",
                    reason=f"{gated.reason}; {note}{suffix}",
                    code=code,
                )
            )
            continue
        refused = _clear_refused(
            refused, gated.repo, gated.number, path=refused_state_path, trouble=trouble
        )
        launched.add((gated.project, gated.repo, gated.number))
        rows.append(
            Gated(
                project=gated.project,
                repo=gated.repo,
                number=gated.number,
                kind=gated.kind,
                verdict=gated.kind,
                reason=f"{gated.reason}; {note}",
                code="",
            )
        )
        started += 1
        if start_budget is not None:
            start_budget -= 1
    return rows, started, blocked, launched


def _local_repo(root, repo, *, git=None):
    """The `[[repo]]` entry name behind tracker repo `repo`.

    The reverse of the one short-to-tracker resolver: the spelling
    itself is decided by `reviewrecord.local_repo` over the root's
    shared short-to-tracker map, so this never grows a second copy
    of the tracker-to-short join. Only the entry whose resolved
    tracker repo names it wins, an entry name that merely equals
    `repo` is not a mapping, and a reported problem is surfaced,
    never masked. Anything else is a `LaunchError` naming the root
    and the repo. `git` names the origin-lookup seam for entries
    without an explicit tracker repo; None is the real runner.
    """
    runner = worktrees.git if git is None else git
    try:
        mapping = syncli.root_short_map(root, runner)
    except settings.SettingsError as problem:
        raise launch.LaunchError(str(problem)) from None
    try:
        short = reviewrecord.local_repo(repo, mapping)
    except ValueError as err:
        raise launch.LaunchError(f"{root}: {err}") from None
    if mapping.get(short) != repo:
        raise launch.LaunchError(f"{root}: no [[repo]] entry feeds tracker repo {repo!r}")
    return short


def _overlay_text(root):
    """The ops root's `agents.overlay.md`, or "" when it is absent."""
    path = os.path.join(root, "agents.overlay.md")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as err:
        raise launch.LaunchError(f"cannot read the agent overlay: {err}") from None


def _worker_prompt(root, tgt, number, title, role=prompts.WORKER_ROLE):
    """A `(workdir, branch) -> text` renderer for a worker-like role.

    `role` is `worker` or `research`: the research prompt answers the
    ticket with one Findings comment instead of a change. Validated
    before the launch makes anything, so a bad override never leaves
    a stray branch behind. The heartbeat lines go on in
    `launch.launch`, not here.
    """
    if role not in (prompts.WORKER_ROLE, "research"):
        raise launch.LaunchError(f"{tgt.repo}#{number}: unknown worker-like role {role!r}")
    try:
        scratch = paths.ticket_scratch_dir(tgt.repo, number)
    except paths.PathError as err:
        raise launch.LaunchError(str(err)) from None
    agents_md = os.path.join(tgt.clone, "AGENTS.md")
    base = {
        "issue": str(number),
        "title": title,
        "checks.test": tgt.resolved["checks.test"],
        "overlay": _overlay_text(root),
        "project_agents_md": (agents_md if os.path.isfile(agents_md) else "AGENTS.md (none found)"),
        "scratch": scratch,
    }
    try:
        prompts.render(role, {**base, "worktree": "-", "branch": "-"}, ops_root=root)
    except prompts.PromptsError as err:
        raise launch.LaunchError(str(err)) from None

    def render_prompt(workdir, branch):
        try:
            return prompts.render(
                role, {**base, "worktree": workdir, "branch": branch}, ops_root=root
            )
        except prompts.PromptsError as err:
            raise launch.LaunchError(str(err)) from None

    return render_prompt


def foreign_worktree_holders(registered, driven, live_units, *, run=None, git=None):
    """{(tracker repo, number): holder unit} for worktrees a live foreign unit holds.

    The plan and claiming passes read this once and gate every
    candidate through it, so a ticket whose worktree another
    launcher's live unit holds shows as foreign-held instead of a
    fresh start. Holder reads go through the same units helpers the
    one worktree-ownership resolver (`units.live_holder`) is built
    from, in bulk: every launcher's service units, registered or not,
    never the registry alone. Only worktrees
    registered in the repo's own clone count, so two projects
    sharing a ticket number in different repos never confuse each
    other. A ticket live under a registered prefix (`live_units`)
    is never foreign: our own live units keep their existing
    verdicts, and the launch path still refuses them first. A repo
    whose target or worktree listing fails is skipped, failing open
    for the display while the launch stays authoritative. An
    unreachable service manager propagates as `units.Unreachable`.
    """
    runner = units.default_run if run is None else run
    git_runner = worktrees.git if git is None else git
    pairs = [
        (project, tracker)
        for project in registered or ()
        for tracker in (driven or {}).get(project.name, ())
    ]
    if not pairs:
        return {}
    listed = units.list_all(run=runner)
    states = {name: active for name, active, _sub in listed}
    live = [name for name, active in states.items() if active in units.LIVE_STATES]
    if not live:
        return {}
    dirs = units.unit_workdirs(live, run=runner)
    if not dirs:
        return {}
    rows = [
        (name, states[name], os.path.realpath(directory) if directory else directory)
        for name, directory in ((name, dirs.get(name)) for name in live)
    ]
    held = {}
    live_set = set(live_units or ())
    for project, tracker in pairs:
        try:
            short = _local_repo(project.root, tracker, git=git_runner)
            tgt = launch.target(project.root, short)
        except (launch.LaunchError, settings.SettingsError):
            continue
        try:
            proc = git_runner(["worktree", "list", "--porcelain"], tgt.clone)
            if proc.returncode != 0:
                continue
            trees = worktrees.parse_worktree_list(proc.stdout)
        except worktrees.WorktreeError:
            continue
        for path, branch in trees.items():
            match = worktrees.TICKET_BRANCH_RE.match(branch or "")
            if not match:
                continue
            key = (tracker, int(match.group("number")))
            if key in live_set or key in held:
                continue
            holder = units.holder_of(os.path.realpath(path), rows)
            if holder is not None:
                held[key] = holder
    return held


def _reviewer_prompt(root, tgt, number, title, author):
    """A `(workdir, branch) -> text` renderer for the reviewer role.

    The worker id rides in the prompt text: the reviewer passes it as
    `review record --author`, and the record refuses a self-review. A
    blank author raises LaunchError before anything is launched, since
    a reviewer that cannot record is a wasted run. The no-claim
    guarantee is the author skip in the claim path, not this guard:
    this renderer runs at launch time, after the claim. Validated
    before the launch makes anything, so a bad override never leaves a
    stray branch behind. The heartbeat lines go on in `launch.launch`,
    not here.
    """
    worker = str(author or "").strip()
    if not worker:
        raise launch.LaunchError(
            f"{tgt.repo}#{number}: a reviewer launch needs the pre-takeover worker id as author"
        )
    block = reviewer_author_block(worker)
    try:
        scratch = paths.ticket_scratch_dir(tgt.repo, number)
    except paths.PathError as err:
        raise launch.LaunchError(str(err)) from None
    agents_md = os.path.join(tgt.clone, "AGENTS.md")
    base = {
        "issue": str(number),
        "title": title,
        "checks.test": tgt.resolved["checks.test"],
        "overlay": _overlay_text(root),
        "project_agents_md": (agents_md if os.path.isfile(agents_md) else "AGENTS.md (none found)"),
        "scratch": scratch,
    }
    try:
        prompts.render(
            reviewrecord.REVIEWER_ROLE, {**base, "worktree": "-", "branch": "-"}, ops_root=root
        )
    except prompts.PromptsError as err:
        raise launch.LaunchError(str(err)) from None

    def render_prompt(workdir, branch):
        try:
            text = prompts.render(
                reviewrecord.REVIEWER_ROLE,
                {**base, "worktree": workdir, "branch": branch},
                ops_root=root,
            )
        except prompts.PromptsError as err:
            raise launch.LaunchError(str(err)) from None
        return text + block

    return render_prompt


def _reprompt_target(registered, driven, stuck_project):
    """A `reprompt_missing_reviews` target resolver over registered projects.

    The owner is the stuck sweep's project lookup when it names one,
    else the first project driving the repo; the target resolves
    through `_local_repo` and `launch.target`, so the clone, the
    branch template and the unit prefix agree with a fresh launch.
    Anything unresolvable reads as no target, and the skip stands.
    """
    by_name = {project.name: project for project in registered}

    def resolve(repo, number):
        owner = None
        if stuck_project is not None:
            try:
                owner = stuck_project(repo, number)
            except settings.SettingsError:
                return None
        if owner is None:
            for name, repos in (driven or {}).items():
                if repo in repos:
                    owner = name
                    break
        entry = by_name.get(owner) if owner else None
        if entry is None:
            return None
        try:
            short = _local_repo(entry.root, repo)
            return launch.target(entry.root, short)
        except (launch.LaunchError, settings.SettingsError):
            return None

    return resolve


def production_reprompt_resume(
    registered, *, store, hold_label, now, hold_labels=None, hold_disagreements=None
):
    """A `reprompt_missing_reviews` resume over the existing launch path.

    Returns `resume_one(repo, number, tgt, message, expect_session=None)`:
    the unit name of the resumed reviewer with the budget note. The
    resume goes through `launch.resume`
    with role reviewer (read-only preserved, like every reviewer
    resume), the store-backed hold check, and the production seams,
    recording the loop as its starter (`started_by="loop"`);
    a held ticket or a missing session raises before anything is
    made, and the caller keeps the skip. `tgt` is the already-resolved
    launch target, so this never resolves settings twice. `hold_labels`
    maps a project name to its resolved `board.hold_label` (the claiming
    pass resolves it once); the check uses the owning project's label,
    falling back to `hold_label`. A project in `hold_disagreements`
    (its entries disagree, resolved once per pass beside the labels)
    raises instead of resuming: the check cannot name the owning
    entry's label. `expect_session` pins the verified reviewer leaf:
    it forwards to `launch.resume`, which refuses when the newest
    leaf moved instead of opening the wrong session.
    """

    def resume_one(repo, number, tgt, message, *, expect_session=None):
        project = projects.for_root(tgt.root, registered)
        if project is None:
            raise launch.LaunchError(f"{repo}#{number}: unknown project for ops root {tgt.root!r}")
        if project.name in (hold_disagreements or {}):
            raise launch.LaunchError(
                f"{repo}#{number}: project {project.name!r} has conflicting "
                "board.hold_label entries, no resume"
            )
        project_label = (hold_labels or {}).get(project.name, hold_label)

        def hold_reason_fn(resume_tgt, resume_number):
            _ = (resume_tgt, resume_number)
            return hold.reason(
                store_labels(store, now), (repo, number), (), hold_label=project_label
            )

        def list_fn(prefix):
            return units.list_units(prefix, run=units.default_run)

        unit, _, _ = launch.resume(
            tgt,
            number,
            message,
            role=reviewrecord.REVIEWER_ROLE,
            hold_reason_fn=hold_reason_fn,
            list_fn=list_fn,
            run=units.default_run,
            usage=disk.production_usage,
            host_ledger_fn=host_ledger.ensure,
            git=worktrees.git,
            started_by="loop",
            expect_session=expect_session,
        )
        return unit

    return resume_one


def _ticket_branch_locator(registered, driven, repo_map):
    """`(clone, branch, default_branch) | None` per ticket branch. Reads only.

    The one resolver the production tip and worktree seams share: the
    owning project (through `driven`), its short repo spelling (through
    the pass's per-project short-to-tracker map), the launch target for
    its clone and templates, and the ticket branch rendered from the
    row title. Anything unresolvable reads as None, so the caller fails
    closed for the ticket instead of aborting the pass.
    """
    by_name = {project.name: project for project in registered or ()}

    def locate(repo, number, title):
        owner = driving_project(driven, repo)
        entry = by_name.get(owner)
        if entry is None:
            return None
        mapping = repo_map or {}
        if repomaps.is_project_maps(mapping):
            shorts = mapping.get(owner, {})
        else:
            shorts = mapping
        short = next((name for name, tracker in shorts.items() if tracker == repo), None)
        if short is None:
            return None
        try:
            tgt = launch.target(entry.root, short)
        except (launch.LaunchError, settings.SettingsError):
            return None
        try:
            branch = worktrees.branch_for(
                number, title or f"{repo}#{number}", template=tgt.branch_template
            )
        except worktrees.WorktreeError:
            return None
        return (tgt.clone, branch, tgt.default_branch)

    return locate


def resolve_ticket_branch(number, rendered, candidates):
    """The ticket branch to read among `candidates`, or None. Pure.

    `rendered` is the branch rendered from the current row title,
    `candidates` the ticket's known branch names by number. The branch
    is named from the title at launch time, so a retitled ticket keeps
    its old-slug branch: the rendered name wins when it is known (no
    retitle, today's behavior), one renamed branch wins alone, and
    none or several unrelated ones read as None so the caller fails
    closed instead of reading another ticket's branch.
    """
    names = worktrees.ticket_branches(number, candidates or ())
    if rendered in names:
        return rendered
    if len(names) == 1:
        return names[0]
    return None


def scan_origin_ticket_branches(clone, number, *, run=None):
    """Ticket `number`'s branch names on origin, or None. Reads only.

    One live `git ls-remote origin` through the push seam (`run`,
    None reading the host): the listing names the candidates, so a
    retitled ticket resolves to its old-slug branch. An unreadable
    listing reads as None, never refusing the pass.
    """
    runner = run or push.default_run
    try:
        proc = runner(["git", "-C", clone, "ls-remote", "origin"], env=None)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    names = []
    for line in (proc.stdout or "").splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1].startswith("refs/heads/"):
            names.append(fields[1][len("refs/heads/") :])
    return worktrees.ticket_branches(number, names)


def production_review_tip_of(registered, driven, repo_map, *, run=None):
    """`(tip, base)` per ticket branch for the reviewer commit check.

    Reads the ticket branch tip and the default branch tip through the
    one `push.remote_head` seam (`run`, None reading the host);
    anything unreadable reads as `""`, which the check refuses as an
    unreadable tip. A retitled ticket keeps its old-slug branch: when
    the rendered tip is unreadable, one live scan names the ticket's
    branch by number before giving up.
    """
    locate = _ticket_branch_locator(registered, driven, repo_map)

    def tip_of(repo, number, title):
        found = locate(repo, number, title)
        if found is None:
            return ("", "")
        clone, branch, default_branch = found
        tip, _proc = push.remote_head(clone, "origin", branch, run=run)
        if not tip:
            scanned = scan_origin_ticket_branches(clone, number, run=run)
            pick = resolve_ticket_branch(number, branch, scanned) if scanned is not None else None
            if pick is not None and pick != branch:
                tip, _proc = push.remote_head(clone, "origin", pick, run=run)
        base, _proc = push.remote_head(clone, "origin", default_branch, run=run)
        return (tip, base)

    return tip_of


def production_resume_worktree_of(registered, driven, repo_map, *, run=None):
    """The ticket workdir for failed-worker resume journaling, else None.

    Matches the ticket branch against the clone's registered worktrees
    by ticket number (`run` injects the listing, None reading the
    host), so a retitled ticket still journals its worktree's state;
    a ticket with no live worktree reads as None, and the resume
    journals nulls instead of refusing.
    """
    locate = _ticket_branch_locator(registered, driven, repo_map)

    def worktree_of(repo, number, title):
        found = locate(repo, number, title)
        if found is None:
            return None
        clone, branch, _default = found
        try:
            if run is None:
                trees = gc.registered_worktrees(clone)
            else:
                trees = gc.registered_worktrees(clone, run=run)
        except gc.GcError:
            return None
        pick = resolve_ticket_branch(number, branch, [name for _, name in trees])
        if pick is None:
            return None
        for path, name in trees:
            if name == pick:
                return path
        return None

    return worktree_of


def production_launcher(
    registered, *, store=None, hold_label=None, hold_labels=None, hold_disagreements=None
):
    """The launch handoff over the existing launch path.

    Returns `launch_one(project, repo, number, kind, agent, title, *,
    now, author=None, idle=())`: the unit name of the started agent
    with the budget note (empty unless the launch ran at a built-in
    default price). `idle` carries the pass's idle set into every
    launch. `start` and
    `fix` launch a worker (a fix reuses the ticket's branch through the
    launch path); `research` launches with the research prompt, which
    answers with one Findings comment instead of a change; `review`
    launches with the reviewer role and the worker id as its author,
    which the prompt carries to record time; `resume` relaunches the
    holder's session with the fix message. Every start records the
    loop as its starter (`started_by="loop"`), so the snapshot tells
    loop starts from hand starts. The
    target resolves from the project's ops root, and the unit starts
    through `launch.launch` (or `launch.resume`) with the production
    seams. A review without an author, a resume without the store-backed
    hold check, and an unknown project all raise `LaunchError` before
    anything is made. A resume carries the fix message unless the caller
    passes its own (a failed-worker resume names the failure instead).
    `hold_labels` maps a project name to its resolved
    `board.hold_label` (the claiming pass resolves it once); a resume
    checks the launching project's label, falling back to `hold_label`.
    A resume for a project in `hold_disagreements` (its entries
    disagree, resolved once per pass beside the labels) raises instead
    of resuming: the check cannot name the owning entry's label.
    Failures raise with the public exit code.
    """

    def launch_one(
        project, repo, number, kind, agent, title, *, now, author=None, idle=(), message=None
    ):
        _ = (agent, now)
        if kind not in admission.KINDS:
            raise launch.LaunchError(f"{repo}#{number}: unknown drive kind {kind!r}")
        if kind == "review" and not (author or "").strip():
            raise launch.LaunchError(
                f"{repo}#{number}: a reviewer launch needs the pre-takeover worker id as author"
            )
        if kind == "resume" and (store is None or hold_label is None):
            raise launch.LaunchError(f"{repo}#{number}: a resume needs the store hold check")
        if kind == "resume" and project in (hold_disagreements or {}):
            raise launch.LaunchError(
                f"{repo}#{number}: project {project!r} has conflicting "
                "board.hold_label entries, no resume"
            )
        entry = next((item for item in registered if item.name == project), None)
        if entry is None:
            raise launch.LaunchError(f"unknown project {project!r} for {repo}#{number}")
        local = _local_repo(entry.root, repo)
        tgt = launch.target(entry.root, local)

        def list_fn(prefix):
            return units.list_units(prefix, run=units.default_run)

        if kind == "review":
            factory = _reviewer_prompt(entry.root, tgt, number, title, author)
            unit, _, note = launch.launch(
                tgt,
                number,
                factory,
                title=title,
                role=reviewrecord.REVIEWER_ROLE,
                list_fn=list_fn,
                run=units.default_run,
                usage=disk.production_usage,
                host_ledger_fn=host_ledger.ensure,
                idle=idle,
                started_by="loop",
                kind="review",
            )
            return unit, note
        if kind == "resume":
            # Validated above: a resume always has the store hold check.
            project_label = (hold_labels or {}).get(project, hold_label)

            def hold_reason_fn(resume_tgt, resume_number):
                _ = (resume_tgt, resume_number)
                return hold.reason(
                    store_labels(store, now), (repo, number), (), hold_label=project_label
                )

            unit, _, note = launch.resume(
                tgt,
                number,
                message or fix_message(repo, number),
                hold_reason_fn=hold_reason_fn,
                list_fn=list_fn,
                run=units.default_run,
                usage=disk.production_usage,
                host_ledger_fn=host_ledger.ensure,
                git=worktrees.git,
                idle=idle,
                started_by="loop",
            )
            return unit, note
        worker_role = "research" if kind == "research" else prompts.WORKER_ROLE
        factory = _worker_prompt(entry.root, tgt, number, title, role=worker_role)
        unit, _, note = launch.launch(
            tgt,
            number,
            factory,
            title=title,
            role=worker_role,
            list_fn=list_fn,
            run=units.default_run,
            usage=disk.production_usage,
            host_ledger_fn=host_ledger.ensure,
            idle=idle,
            started_by="loop",
            kind=kind,
        )
        return unit, note

    return launch_one


@dataclass(frozen=True)
class MergeCandidate:
    """One auto-merge attempt: the ticket, the forge PR, and the approved pin.

    `ticket_repo` is the review record's own spelling (the short name
    the record was written under); `forge_repo` is the store's tracker
    spelling. `pin` is the record's commit: the merge proves the PR
    head still equals it, refusing a malformed pin as a usage error
    instead of crashing the pass.
    """

    project: str
    ticket_repo: str
    number: int
    forge_repo: str
    pr_number: int
    pin: str


@dataclass(frozen=True)
class MergeOutcome:
    """One auto-merge attempt, as plain data.

    The merge seam returns this instead of reaching into the merge
    verb, so the drive never imports the forge: host read paths stay
    forge-free. `merged` with `merge_sha` reports a landing;
    `blocked` carries one `"name: detail"` entry per failing row of
    an evaluated merge; `error` names why the attempt itself never
    evaluated (a refused or unreachable forge, a usage error).
    """

    merged: bool
    merge_sha: str | None
    blocked: tuple = ()
    error: str = ""


def merge_candidate(by_key, projects_for, reviews) -> MergeCandidate | None:
    """The single auto-merge candidate. Pure.

    `by_key` maps `(repo, number)` to the pass's rows with their
    linked pulls (the same map the gate read, so no second lookup);
    `projects_for` maps each key to its owning project (rows no
    project requested carry none and are skipped); `reviews` maps
    each key to its latest review record. The first sorted key with
    an open row, exactly one open linked pull, and an approving
    record wins; anything else is None, so selecting a candidate
    costs zero forge calls. The merge itself re-proves every
    criterion through the serialized merge path, including that the
    head still equals the pin.
    """
    for key in sorted(by_key):
        project = projects_for.get(key, "")
        if not project:
            continue
        row = by_key[key]
        if row.state != "open":
            continue
        pulls = eligibility.open_pulls(row.pulls)
        if len(pulls) != 1:
            continue
        record = reviews.get(key)
        if not isinstance(record, dict) or not reviewrecord.approves(record):
            continue
        pin = str(record.get("commit") or "").strip().lower()
        if not pin:
            continue
        ticket_repo = str(record.get("repo") or "") or row.repo
        return MergeCandidate(project, ticket_repo, row.number, row.repo, pulls[0].number, pin)
    return None


#: The auto-merge setting the pass resolves per project. A repeated
#: fact: the registry owns it under `merge.AUTO_SETTING`, and the
#: settings test asserts the two spellings agree, so a rename cannot
#: silently desync them. The drive keeps its own spelling because
#: importing the merge verb would pull the forge into the host read
#: paths (see the serve closure test).
MERGE_AUTO_SETTING = "merge.auto"


def _auto_merge_projects(registered, merge_auto, err) -> dict:
    """`{project name: auto-merge on}` for this pass.

    A mapping is a per-project allowlist (missing names read as
    false); a bool applies pass-wide; None resolves each project's
    own `merge.auto` setting, failing closed to false on an
    unreadable config, with one line naming the project.
    """
    if isinstance(merge_auto, Mapping):
        return {project.name: bool(merge_auto.get(project.name, False)) for project in registered}
    if isinstance(merge_auto, bool):
        return {project.name: merge_auto for project in registered}
    auto = {}
    for project in registered:
        try:
            auto[project.name] = settings.load(root=project.root)[MERGE_AUTO_SETTING]
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=err)
            auto[project.name] = False
    return auto


def _attempt_auto_merge(merge_run, candidate, err) -> None:
    """One serialized merge attempt for the candidate. Never raises.

    `merge_run` is the injected merge seam: it takes the candidate
    and returns a `MergeOutcome` (production runs the same
    `merge.run_merge` path as `korapy merge`, per-repo lock, full
    rows and post-merge verify included, translating its rows and
    its merge and forge errors into the outcome). The step logs the
    merge, every blocking row, or the reason the attempt never
    evaluated, and never changes the pass exit code.
    """
    ref = f"{candidate.forge_repo}#{candidate.pr_number}"
    ticket = f"{candidate.ticket_repo}#{candidate.number}"
    outcome = merge_run(candidate)
    if outcome.merged:
        print(f"korapy drive: merged {ref} for {ticket} at {outcome.merge_sha}", file=err)
        return
    if outcome.error:
        print(f"korapy drive: cannot merge {ref} for {ticket}: {outcome.error}", file=err)
        return
    blocking = "; ".join(outcome.blocked)
    print(f"korapy drive: not merged {ref} for {ticket}: {blocking or 'no blocking row'}", file=err)


class _LiveEvents(list):
    """Journal events that hit the file on every append. Internal to the pass.

    The pass used to buffer every decision event and flush them only
    in `finish`, so a crash after a launch lost the start journal. The
    list still buffers (for the `pass_end` counts) but every append
    also appends to the journal file at once, warning and continuing
    when the file is unwritable, exactly as the old flush did.
    """

    def __init__(self, path, err):
        super().__init__()
        self._path = path
        self._err = err

    def append(self, entry):
        super().append(entry)
        try:
            log_event(self._path, entry)
        except OSError as problem:
            print(f"korapy drive: cannot write the journal: {problem}", file=self._err)


class _DayUnits:
    """The day counter, charged per launch. Internal to the pass.

    The pass used to write the day counter once at the end, so a
    crash after a launch left the starts uncounted. Each launch takes
    one unit just before it runs (persisted at once, warning and
    continuing when the file is unwritable, exactly as the old final
    write did) and a failed launch gives its unit back, so the file
    always shows the launches that actually happened.
    """

    def __init__(self, path, today, used, err):
        self._path = path
        self._today = today
        self.total = used
        self._err = err

    def take(self):
        """Persist one more launched start, just before its launch."""
        self.total += 1
        self._sync()

    def give_back(self):
        """Return a unit whose launch failed, persisting at once."""
        self.total = max(0, self.total - 1)
        self._sync()

    def _sync(self):
        try:
            write_day_count(self._path, self._today, self.total)
        except OSError as problem:
            print(f"korapy drive: cannot write the day counter: {problem}", file=self._err)


def _orphan_release_count(events) -> int:
    """The orphan releases in these journal events. Pure.

    The crash path's `pass_end.released`, matching the clean pass's
    `released` counter (the claiming pass counts orphan recovery only).
    The count itself lives in `korapy.drivestate`, next to the snapshot
    view that reports it; this stays as the pass's own name for it.
    """
    return drivestate.orphan_release_count(events)


def _pass_end_entry(events, *, at, code, started, skipped, released, start_wall) -> dict:
    """One `pass_end` journal entry from the buffered events. Pure."""
    return {
        "event": "pass_end",
        "at": at,
        "exit": code,
        "started": started,
        "skipped_by_reason": skipped,
        "released": released,
        "gave_up": sum(1 for entry in events if entry.get("event") == "give_up"),
        "duration_s": round(at - start_wall, 3),
    }


@dataclass
class ReclaimOutcome:
    """What one reclaim sweep did: removed and kept paths plus notes."""

    removed: list[str]
    kept: list[tuple[str, str]]
    notes: tuple[str, ...]
    swept: bool


#: The hygiene sweep order within one pass: ticket-keyed directories
#: before images, so one sweep reaches the images a just-removed
#: directory was pinning. Worktree removals run before all of these.
HYGIENE_SWEEP_ORDER = {
    hygiene.HYGIENE_DIR: 0,
    hygiene.HYGIENE_SESSION: 1,
    hygiene.HYGIENE_IMAGE: 2,
}


def _worktree_ticket(repo, branch):
    """`(repo, number)` the ticket branch names, else None.

    Only a `<type>/<n>-<slug>` branch proves its ticket: a worktree on
    any other branch never reads as a ticket's, so the live-unit hold
    check below cannot misfire on it. The hold check is ticket-scoped;
    an unreadable live set keeps every planned registered row instead.
    """
    match = worktrees.TICKET_BRANCH_RE.match(branch or "")
    if match is None:
        return None
    return (repo, int(match.group("number")))


def _worktree_size(path):
    """Bytes under `path`, 0 when unreadable (ordering only)."""
    try:
        return disk.measure(path)
    except Exception:  # noqa: BLE001 - an unreadable tree orders last, never fails
        return 0


def _newly_opened_tickets(before, after, now):
    """Tickets with an open entry in `after` that `before` did not hold open. Pure.

    Compared per entry and ticket: a fresh agent on a ticket an older
    open entry already names reads as new, and so does an open entry
    whose ticket changed since `before`.
    """

    def opened(entries):
        found = set()
        for entry in entries:
            ticket = registry.ticket_of(entry)
            if ticket is None:
                continue
            if registry.status(entry, now) in (registry.FINISHED, registry.GONE):
                continue
            found.add((entry.get("id"), entry.get("started_at"), ticket))
        return found

    return frozenset(ticket for _id, _at, ticket in opened(after) - opened(before))


def sweep_worktree_rows(
    ops_root,
    hroots,
    *,
    live,
    worktrees_setting,
    gc_plan,
    pr_index_fn,
    git_run,
    opened=frozenset(),
):
    """`(removable, kept, notes, roots)` planning one root's worktree phase.

    Every repo clone of the ops root is audited with the `gc` proof:
    a registered worktree whose branch is landed or merged, whose tree
    is clean and which holds nothing outside the base is removable,
    and so is a planned dangling directory; the branch itself stays,
    never deleted. A registered worktree whose ticket has a live unit
    is kept, and so is a merged-but-dirty or unpushed worktree, with
    its `gc` reason, reported once instead of retried silently; rows
    that were never candidates (the main checkout, open branches) stay
    silent. The live-unit hold check is ticket-scoped: only a
    ticket-named branch can read as held, while an unreadable live
    set (`live is None`) keeps every planned registered row with the
    "live units unreadable" reason, ticket-named or not. `opened`
    holds the tickets a registry entry opened on since the plan: the
    re-check keeps their worktrees like a live unit's. `roots`
    holds the worktree roots the remover is contained to. A repo the
    sweep cannot read is noted and skipped, never fatal: other repos
    still sweep.
    """
    removable = []
    kept = []
    notes = []
    wt_roots = []
    setting = worktrees_setting
    if setting is None:
        setting = settings.REGISTRY["git.worktrees"].default
    try:
        names = settings.repo_names(ops_root)
    except settings.SettingsError as err:
        notes.append(f"reclaim skipped {ops_root}: {err}")
        return removable, kept, notes, wt_roots
    try:
        managed = tuple(hroots.values())
    except AttributeError:
        managed = ()
    for name in names:
        try:
            resolved = settings.load(root=ops_root, repo=name)
            clone = settings.abs_clone(ops_root, resolved["clone.path"])
        except (settings.SettingsError, KeyError) as err:
            notes.append(f"reclaim skipped {ops_root} repo {name}: {err}")
            continue
        try:
            wt_root = worktrees.root(os.path.realpath(clone), setting)
        except worktrees.WorktreeError as err:
            notes.append(f"reclaim note {ops_root} repo {name}: {err}")
            continue
        wt_roots.append(wt_root)
        try:
            index, note = pr_index_fn(clone)
        except Exception as err:  # noqa: BLE001 - an unreadable forge keeps worktrees
            notes.append(f"reclaim note {ops_root} repo {name}: {err}")
            continue
        if note:
            notes.append(f"repo {name}: {note}")
        try:
            plan = gc_plan(clone, pr_index=index, root=setting, run=git_run, managed=managed)
        except Exception as err:  # noqa: BLE001 - an unreadable clone keeps worktrees
            notes.append(f"reclaim note {ops_root} repo {name}: {err}")
            continue
        for row in plan.registered:
            if row.planned:
                if live is None:
                    kept.append((row.path, "live units unreadable"))
                    continue
                ticket = _worktree_ticket(name, row.branch)
                if ticket is not None and ticket in live:
                    kept.append(
                        (
                            row.path,
                            f"a live unit holds ticket {ticket[0]}-{ticket[1]}",
                        )
                    )
                    continue
                if ticket is not None and ticket in opened:
                    kept.append(
                        (
                            row.path,
                            f"an agent opened ticket {ticket[0]}-{ticket[1]} since the plan",
                        )
                    )
                    continue
                removable.append((clone, row.path, row.reason, _worktree_size(row.path)))
            elif row.category in gc.SAFE:
                kept.append((row.path, row.reason))
        for row in plan.dangling:
            if row.planned:
                removable.append((clone, row.path, row.reason, _worktree_size(row.path)))
            else:
                kept.append((row.path, row.reason))
    return removable, kept, notes, wt_roots


def reclaim_due(*, now, finished, last_sweep, every_s) -> bool:
    """Whether the reclaim sweep runs this pass. Pure.

    A finished ticket always triggers a sweep (its artifacts may be
    reclaimable now); otherwise the sweep runs on the first pass with
    no stamp, and then once the period has elapsed since the last one.
    """
    if finished:
        return True
    if last_sweep is None:
        return True
    return now - last_sweep >= every_s


def load_reclaim_stamp(path):
    """The last reclaim sweep time, tolerant of a missing file.

    A missing or corrupt stamp reads as None (sweep due): the stamp
    self-heals on the next completed sweep.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return None
    stamp = raw.get("last_sweep") if isinstance(raw, dict) else None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    return float(stamp)


def save_reclaim_stamp(path, *, now):
    """Persist the sweep time, atomically. Raises OSError."""
    parent = os.path.dirname(path)
    if parent:
        paths.ensure_dir(parent)
    paths.atomic_write_text(path, json.dumps({"last_sweep": now}, sort_keys=True))


def production_registry_entries(path=None):
    """`registry.load_all`, or None when the agents dir cannot be listed.

    The reclaim sweep skips on None (an unreadable registry proves
    nothing); `registry.load_all` alone reads an unreadable dir as no
    entries, which the sweep would mistake for no agents. `path`
    overrides the agents dir the way `registry.load_all` allows, so
    tests can point at a temp dir.
    """
    try:
        os.listdir(registry.agents_dir(path))
    except OSError:
        return None
    return registry.load_all(path)


def reclaim_sweep(
    ops_roots,
    *,
    now,
    max_paths,
    make_remove,
    remove_image,
    scan,
    list_images=None,
    list_containers=None,
    resolve_tags=None,
    entries,
    live,
    list_worktrees,
    worktrees_setting,
    entries_fn=None,
    live_fn=None,
    env=None,
    gc_plan=None,
    pr_index_fn=None,
    git_run=None,
):
    """Plan and bounded-apply the ordered reclaim sweep for every ops root.

    `ops_roots` holds the distinct ops roots to sweep. The sweep runs
    in order: merged tickets' worktrees first (the `gc` proof, with
    the branch staying, never deleted), then ticket-keyed directories,
    then images, so one sweep reaches the images a just-removed
    worktree was pinning. Only the first `max_paths` removals are
    applied, so one pass never spends itself deleting (zero applies
    nothing and does not count as swept). `make_remove` builds the
    contained remover over the swept roots and `remove_image` removes
    one image ID; both are required with no default: a caller that
    passes nothing fails closed instead of falling back to a real
    deletion. `scan`, `list_images`, `list_containers`, `resolve_tags`,
    `entries`, `live`, `list_worktrees` and `worktrees_setting` are
    the `hygiene.plan` seams (`entries=None` skips the sweep: an
    unreadable registry proves nothing, while a failed worktree
    listing only keeps that root's rows, like the `disk` plan).
    A root with due rows re-resolves its live-tag set just before
    `hygiene.apply`, so a tag that went live since the plan keeps
    the row with its reason instead of reaching `docker rmi`.
    `resolve_tags(script, checkouts)` runs one image rule's tag
    script; it is required when an image rule exists, and a missing
    seam refuses naming the rule, like the listing seams. `gc_plan`,
    `pr_index_fn` and `git_run` are the worktree-phase seams (the
    `gc.plan` proof, the per-clone `{branch: state}` index with its
    note, and the git runner); all three or none, else the sweep
    refuses: with none the worktree phase is skipped, like a checkout
    with no ticket rules. An image rule with no listing seams refuses
    loudly through `hygiene.plan`. Each due root's worktrees are
    re-listed just before `hygiene.apply` with freshly resolved live
    tags, so a reappeared worktree is kept with its fresh reason.
    `entries_fn` and `live_fn` are the optional apply-time readers for
    the other two snapshots: when set, the sweep re-reads both once
    per phase, after planning it and before its whole re-verification
    (the worktree re-check, then `hygiene.apply`), so a reopened entry
    or a unit started by then is kept too, with its fresh reason. A
    unit that starts during the re-verification or the removals is
    still missed. Without them the plan snapshot stands. A re-read that
    finds the registry unreadable (a None return or a raising reader)
    keeps every due row and worktree: nothing is proven.
    A root whose rules are unusable is skipped with a note; other
    roots still sweep. Roots sharing ground across different ops
    roots are all skipped: one tree never sweeps under two owners.
    """
    if max_paths <= 0:
        return ReclaimOutcome([], [], (), False)
    if not ops_roots or entries is None:
        return ReclaimOutcome([], [], (), False)
    seams = (gc_plan, pr_index_fn, git_run)
    if any(seam is None for seam in seams) and not all(seam is None for seam in seams):
        raise settings.SettingsError(
            "reclaim sweep needs gc_plan, pr_index_fn and git_run together"
        )
    do_worktrees = all(seam is not None for seam in seams)
    loaded = []
    notes: list[str] = []
    for root in dict.fromkeys(ops_roots):
        try:
            rules = hygiene.rules(root)
        except settings.SettingsError as err:
            notes.append(f"reclaim skipped {root}: {err}")
            continue
        if not rules:
            continue
        try:
            hroots = hygiene.declared_roots(
                rules, root=root, env=env, worktrees_setting=worktrees_setting
            )
        except settings.SettingsError as err:
            notes.append(f"reclaim skipped {root}: {err}")
            continue
        if not hroots and not any(rule.kind == "image" for rule in rules.values()):
            continue
        loaded.append((root, rules, hroots))
    skipped, overlap_notes = hygiene.cross_root_overlaps(
        [(root, hroots) for root, _rules, hroots in loaded]
    )
    notes.extend(overlap_notes)
    swept_images = sorted(
        name
        for root, rules, _hroots in loaded
        if root not in skipped
        for name, rule in rules.items()
        if rule.kind == "image"
    )
    if swept_images and resolve_tags is None:
        raise settings.SettingsError(f"[hygiene.{swept_images[0]}] needs the tag script seam")

    def reread():
        """The apply-time `(entries, live)`, None for an unreadable one."""
        try:
            fresh_entries = entries_fn() if entries_fn is not None else entries
        except (settings.SettingsError, OSError):
            fresh_entries = None
        try:
            fresh_live = live_fn() if live_fn is not None else live
        except (settings.SettingsError, OSError):
            fresh_live = None
        return fresh_entries, fresh_live

    removed: list[str] = []
    kept: list[tuple[str, str]] = []
    wt_roots_all: list[str] = []
    if do_worktrees:
        assert gc_plan is not None and pr_index_fn is not None and git_run is not None
        victims = []
        for root, rules, hroots in loaded:
            if root in skipped:
                continue
            removable, wt_kept, wt_notes, wt_roots = sweep_worktree_rows(
                root,
                hroots,
                live=live,
                worktrees_setting=worktrees_setting,
                gc_plan=gc_plan,
                pr_index_fn=pr_index_fn,
                git_run=git_run,
            )
            notes.extend(wt_notes)
            kept.extend(wt_kept)
            victims.extend(removable)
            wt_roots_all.extend(wt_roots)
        victims.sort(key=lambda item: item[3], reverse=True)
        victims = victims[:max_paths]
        wt_entries, wt_live = reread() if victims else (None, None)
        if victims and wt_entries is None:
            kept.extend(
                (path, "registry unreadable at apply") for _clone, path, _proof, _size in victims
            )
        elif victims:
            opened = _newly_opened_tickets(entries, wt_entries, now)
            fresh_paths = set()
            fresh_reasons = {}
            for root, rules, hroots in loaded:
                if root in skipped:
                    continue
                fresh, fresh_kept, _, _ = sweep_worktree_rows(
                    root,
                    hroots,
                    live=wt_live,
                    opened=opened,
                    worktrees_setting=worktrees_setting,
                    gc_plan=gc_plan,
                    pr_index_fn=pr_index_fn,
                    git_run=git_run,
                )
                fresh_paths.update(path for _clone, path, _proof, _size in fresh)
                fresh_reasons.update(fresh_kept)
            ground = [os.path.realpath(r) for r in wt_roots_all]
            remove_wt = make_remove(
                [hroot for _root, _rules, hroots in loaded for hroot in hroots.values()]
                + wt_roots_all
            )
            for _clone, path, _proof, size in victims:
                if path in fresh_reasons or path not in fresh_paths:
                    kept.append((path, fresh_reasons.get(path, "no longer planned")))
                    continue
                if not any(worktrees.inside(os.path.realpath(path), one) for one in ground):
                    kept.append((path, "escapes its declared root"))
                    continue
                try:
                    remove_wt(path)
                except Exception as err:  # noqa: BLE001 - one failure never stops the rest
                    kept.append((path, hygiene.removal_reason(size, err)))
                else:
                    removed.append(path)
    remaining = max_paths - len(removed)
    gone = {os.path.realpath(path) for path in removed}
    planned = []
    for root, rules, hroots in loaded:
        if root in skipped:
            continue
        listing = list_worktrees(root, worktrees_setting)
        pairs = (
            None
            if listing.failed
            else [pair for pair in listing.pairs if os.path.realpath(pair[0]) not in gone]
        )
        live_tags = hygiene.root_live_tags(
            root,
            rules,
            list(listing.mains),
            None if pairs is None else list(pairs),
            resolve=resolve_tags,
        )
        rows, plan_notes = hygiene.plan(
            rules,
            hroots,
            now=now,
            scan=scan,
            entries=entries,
            live=live,
            worktrees=pairs,
            mains=list(listing.mains),
            list_images=list_images,
            list_containers=list_containers,
            live_tags=live_tags,
        )
        notes.extend(plan_notes)
        notes.extend(listing.notes)
        planned.append((root, rules, hroots, rows, listing, pairs))
    ordered = (
        sorted(
            (
                row
                for _root, _rules, _hroots, rows, _listing, _pairs in planned
                for row in rows
                if row.safe
            ),
            key=lambda row: (HYGIENE_SWEEP_ORDER.get(row.kind, 3), -row.bytes),
        )[:remaining]
        if remaining > 0
        else []
    )
    if not removed and not ordered:
        return ReclaimOutcome([], kept, tuple(notes), True)
    wanted = set(ordered)
    apply_entries, apply_live = reread()
    if apply_entries is None:
        for row in ordered:
            kept.append((row.path, "registry unreadable at apply"))
        return ReclaimOutcome(removed, kept, tuple(notes), True)
    remove = make_remove(
        [
            hroot
            for _root, _rules, hroots, _rows, _listing, _pairs in planned
            for hroot in hroots.values()
        ]
        + wt_roots_all
    )
    for root, rules, hroots, rows, _listing, _pairs in planned:
        due = [row for row in rows if row in wanted]
        if not due:
            continue
        listing = list_worktrees(root, worktrees_setting)
        pairs = (
            None
            if listing.failed
            else [pair for pair in listing.pairs if os.path.realpath(pair[0]) not in gone]
        )
        live_tags = hygiene.root_live_tags(
            root,
            rules,
            list(listing.mains),
            None if pairs is None else list(pairs),
            resolve=resolve_tags,
        )
        result = hygiene.apply(
            due,
            rules=rules,
            roots=hroots,
            now=now,
            scan=scan,
            entries=apply_entries,
            live=apply_live,
            worktrees=pairs,
            mains=list(listing.mains),
            remove=remove,
            remove_image=remove_image,
            list_images=list_images,
            list_containers=list_containers,
            live_tags=live_tags,
        )
        removed.extend(result.removed)
        kept.extend(result.kept)
    return ReclaimOutcome(removed, kept, tuple(notes), True)


def _maybe_reclaim(
    registered,
    *,
    now,
    finished,
    err,
    journal,
    make_remove,
    remove_image=None,
    scan,
    list_images=None,
    list_containers=None,
    resolve_tags=None,
    entries_fn,
    live_fn,
    list_worktrees,
    worktrees_setting,
    max_paths,
    every_s,
    state_path,
    env=None,
    gc_plan=None,
    pr_index_fn=None,
    git_run=None,
):
    """Run the reclaim sweep when wired and due; never fail the pass.

    The step is wired only when every seam is set (a missing seam or a
    zero `max_paths` skips quietly: nothing is proven, nothing is
    deleted). The registry entries and live set are read lazily
    through `entries_fn` and `live_fn`, only once the sweep is due, so
    a skipped pass costs no host reads; an unreadable registry (None)
    skips the sweep, since nothing is proven, and the sweep re-reads
    both just before applying, so an entry reopened or a unit started
    mid-sweep is kept. A finished ticket sweeps
    at once; otherwise the stamp in `state_path` gates the period,
    defaulting to `reclaim.every_s` (with no stamp the sweep runs
    once, then the stamp gates the period). The listing and tag
    seams pass through unset: with no image rules they never fire,
    and an image rule with no listing or tag seams skips the sweep
    loudly through `hygiene.plan` and `reclaim_sweep`. The
    worktree-phase seams (`gc_plan`, `pr_index_fn`, `git_run`) pass
    through unset too: with none the sweep skips merged worktrees and
    reclaims hygiene rows only. Each removal
    prints one line and journals a `reclaim` event, and each skipped
    root prints and journals its skip note, so a disabled automatic
    reclaim stays visible. A skipped root or
    a failed sweep never changes the exit code: hygiene must never
    break dispatch (bad rules stay loud through the `hygiene` doctor
    row and `korapy disk`).
    """
    limit = DEFAULT_RECLAIM_MAX_PATHS if max_paths is None else max_paths
    if (
        make_remove is None
        or remove_image is None
        or scan is None
        or entries_fn is None
        or live_fn is None
        or list_worktrees is None
        or worktrees_setting is None
        or limit <= 0
    ):
        return
    period = DEFAULT_RECLAIM_EVERY_S if every_s is None else every_s
    try:
        last = load_reclaim_stamp(state_path) if state_path is not None else None
        if state_path is None and not finished:
            return
        if not reclaim_due(now=now, finished=finished, last_sweep=last, every_s=period):
            return
        entries = entries_fn()
        if entries is None:
            return
        outcome = reclaim_sweep(
            [project.root for project in registered],
            now=now,
            max_paths=limit,
            make_remove=make_remove,
            remove_image=remove_image,
            scan=scan,
            list_images=list_images,
            list_containers=list_containers,
            resolve_tags=resolve_tags,
            entries=entries,
            live=live_fn(),
            list_worktrees=list_worktrees,
            worktrees_setting=worktrees_setting,
            entries_fn=entries_fn,
            live_fn=live_fn,
            env=env,
            gc_plan=gc_plan,
            pr_index_fn=pr_index_fn,
            git_run=git_run,
        )
    except (settings.SettingsError, OSError) as problem:
        print(f"korapy drive: reclaim skipped ({problem})", file=err)
        return
    if outcome.swept and state_path is not None:
        try:
            save_reclaim_stamp(state_path, now=now)
        except OSError as problem:
            print(f"korapy drive: cannot write the reclaim stamp: {problem}", file=err)
    for path in outcome.removed:
        print(f"korapy drive: reclaimed {path}", file=err)
        if journal is not None:
            journal.append({"event": "reclaim", "at": now, "path": path})
    for note in outcome.notes:
        if not note.startswith("reclaim skipped"):
            continue
        print(f"korapy drive: {note}", file=err)
        if journal is not None:
            journal.append({"event": "reclaim", "at": now, "note": note})


def manual_reclaim(
    ops_roots,
    *,
    now,
    out,
    err,
    max_paths,
    make_remove,
    remove_image,
    scan,
    list_images,
    list_containers,
    resolve_tags,
    entries,
    live,
    list_worktrees,
    worktrees_setting,
    state_path,
    entries_fn=None,
    live_fn=None,
    env=None,
    as_json=False,
    gc_plan=None,
    pr_index_fn=None,
    git_run=None,
):
    """Run the loop's bounded sweep on demand; return the exit code.

    The `drive reclaim` verb: the same `reclaim_sweep` the pass runs,
    but at once (the period never gates a manual run) and with the
    stamp saved afterwards, so the next automatic sweep still waits
    its period. `entries` and `live` are values, not readers: a manual
    run always sweeps, so nothing is lazily gated; `entries_fn` and
    `live_fn` are the sweep's apply-time re-readers. Returns `OK` when
    the sweep ran (even when nothing was reclaimable) and `NO` when
    it was skipped (disabled, no roots, or an unreadable registry:
    nothing is proven). When every root was skipped and nothing was
    removed, the verb refuses with `USAGE`: a manual run against only
    broken rules must not read as success. Per-repo transient notes
    (`reclaim note ...`: an unreadable forge index, clone, or worktree
    root) never refuse on their own: only unusable rules do, so one
    unmounted clone reads as a note, not a usage error. A stamp that cannot be
    written warns and keeps `OK`: the sweep already happened. Human
    output names each removal, keep and note; `--json` prints the
    outcome document instead. Nothing is journaled: the journal
    belongs to a pass. Bad rules refuse with `USAGE` and host
    failures with `UNREACHABLE`, the `disk` command's precedent.
    """
    if max_paths <= 0:
        print("korapy drive reclaim: sweep disabled (max_paths is 0)", file=out)
        return NO
    if not ops_roots:
        print("korapy drive reclaim: no registered projects", file=out)
        return NO
    if entries is None:
        print("korapy drive reclaim: registry unreadable: nothing is proven", file=out)
        return NO
    try:
        outcome = reclaim_sweep(
            list(ops_roots),
            now=now,
            max_paths=max_paths,
            make_remove=make_remove,
            remove_image=remove_image,
            scan=scan,
            list_images=list_images,
            list_containers=list_containers,
            resolve_tags=resolve_tags,
            entries=entries,
            live=live,
            list_worktrees=list_worktrees,
            worktrees_setting=worktrees_setting,
            entries_fn=entries_fn,
            live_fn=live_fn,
            env=env,
            gc_plan=gc_plan,
            pr_index_fn=pr_index_fn,
            git_run=git_run,
        )
    except settings.SettingsError as problem:
        print(f"korapy drive reclaim: {problem}", file=err)
        return USAGE
    except OSError as problem:
        print(f"korapy drive reclaim: {problem}", file=err)
        return UNREACHABLE
    refused = not outcome.removed and any(
        note.startswith("reclaim skipped") for note in outcome.notes
    )
    if state_path is not None:
        try:
            save_reclaim_stamp(state_path, now=now)
        except OSError as problem:
            print(f"korapy drive: cannot write the reclaim stamp: {problem}", file=err)
    if as_json:
        out.write(
            json.dumps(
                {
                    "swept": outcome.swept,
                    "removed": list(outcome.removed),
                    "kept": [{"path": path, "reason": reason} for path, reason in outcome.kept],
                    "notes": list(outcome.notes),
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        return USAGE if refused else OK
    for path in outcome.removed:
        print(f"reclaimed {path}", file=out)
    for path, reason in outcome.kept:
        print(f"kept: {path} ({reason})", file=out)
    for note in outcome.notes:
        print(f"note: {note}", file=out)
    return USAGE if refused else OK


def _starve_sender(err):
    """The default starvation sender: the notification text to the pass log stream."""

    def send(text, *, key=None):
        _ = key
        print(text, file=err)

    return send


def _update_starve_state(
    state_path, records, *, line, live, cap, now, passes, renotify_s, send, err
):
    """Fold fresh pass lines into the episode state, notifying on change. Impure.

    `records` are the trailing pass lines the verdict reads; `line` is
    the newest. A starved verdict sets (or continues) the episode and
    notifies once per episode plus once per window; any other verdict
    clears it, so recovery is quiet. Every write failure raises for the
    caller to warn on: accounting never stops the pass.
    """
    threshold = starve.resolve_passes(passes)
    window = starve.resolve_renotify_s(renotify_s)
    verdict, cause = starve.verdict(records, passes=threshold)
    state = starve.load_state(state_path)
    new_state, notify = starve.update_on_pass(
        state,
        verdict=verdict,
        cause=cause,
        at=now,
        startable=line["startable"],
        live=live,
        cap=cap,
        passes=threshold,
        renotify_s=window,
    )
    if new_state is None:
        starve.clear_state(state_path)
    else:
        starve.save_state(state_path, new_state)
    if notify is not None:
        text, key = notify
        sender = send if send is not None else _starve_sender(err)
        sender(text, key=key)


def _record_starvation(
    *,
    log_path,
    state_path,
    rows,
    started,
    live,
    cap,
    rest_budget,
    now,
    passes,
    renotify_s,
    send,
    err,
):
    """Append one starvation pass line and fold it into the episode. Impure.

    Warns-and-continues failures belong to the caller: the pass reads
    the log back for the verdict, so a corrupt log raises here and the
    doctor fails closed on the same corruption there.
    """
    if rest_budget is not None:
        spent = rest_budget.spent
        allowance = rest_budget.max_calls
        exhausted = bool(rest_budget.exhausted)
    else:
        spent = None
        allowance = None
        exhausted = False
    line = starve.summarize(
        rows,
        started=started,
        live=live,
        cap=cap,
        requests_spent=spent,
        requests_cap=allowance,
        rest_exhausted=exhausted,
    )
    line["at"] = now
    if log_path is not None:
        starve.append_pass_line(log_path, line)
    if state_path is None:
        return
    if log_path is not None:
        records = starve.read_pass_lines(log_path)
    else:
        records = [line]
    _update_starve_state(
        state_path,
        records,
        line=line,
        live=live,
        cap=cap,
        now=now,
        passes=passes,
        renotify_s=renotify_s,
        send=send,
        err=err,
    )


def _record_read_starvation(path, read_starved, *, now, passes, err) -> None:
    """Fold this pass's share-starved projects into the read record. Impure.

    None path records nothing. The stored consecutive counts survive
    across passes, so the next pass serves the starved projects first
    and the doctor names a project only after `passes` consecutive
    starved passes; a pass with nothing starved clears the record, so
    recovery is quiet. A missing file reads as no prior starvation.
    A present-but-unreadable file warns and starts over, while the
    doctor fails closed on the same file; a write failure warns and
    the pass continues.
    """
    if path is None:
        return
    try:
        with open(path, encoding="utf-8") as handle:
            previous = json.load(handle)
    except FileNotFoundError:
        previous = None
    except (OSError, ValueError) as problem:
        print(f"korapy drive: cannot read read-starvation state: {problem}", file=err)
        previous = None
    state = starve.update_read_starvation(previous, read_starved, passes=passes, at=now)
    try:
        if state["starved"]:
            starve.save_state(path, state)
        else:
            starve.clear_state(path)
    except OSError as problem:
        print(f"korapy drive: cannot record read starvation: {problem}", file=err)


def _record_pacer_starvation(path, pacer_hit, *, now, passes, err) -> None:
    """Fold this pass's bucket stall into the pacer record. Impure.

    None path records nothing. The consecutive count survives across
    passes, so the doctor names the bucket only after `passes`
    consecutive stalled passes; a clean pass clears the record, so
    recovery is quiet. A missing file reads as no prior stall. A
    present-but-unreadable file warns and starts over, while the
    doctor fails closed on the same file; a write failure warns and
    the pass continues.
    """
    if path is None:
        return
    try:
        with open(path, encoding="utf-8") as handle:
            previous = json.load(handle)
    except FileNotFoundError:
        previous = None
    except (OSError, ValueError) as problem:
        print(f"korapy drive: cannot read pacer-starvation state: {problem}", file=err)
        previous = None
    state = starve.update_pacer_starvation(previous, pacer_hit, passes=passes, at=now)
    try:
        if state["starved"]:
            starve.save_state(path, state)
        else:
            starve.clear_state(path)
    except OSError as problem:
        print(f"korapy drive: cannot record pacer starvation: {problem}", file=err)


def _dashboard_api_sender(err):
    """The default dashboard API sender: the alert text to the pass log stream."""

    def send(text):
        print(text, file=err)

    return send


def _record_dashboard_api(
    *, addr, installed, probe=None, state_path=None, alert_after_s=None, send=None, err, now
) -> None:
    """Probe the dashboard API and fold the reading into the outage state. Impure.

    Prints one line per pass naming the API state, and past the
    resolved `alert_after_s` seconds down prints one `ALERT` line plus
    one recovery line when the API answers again, so the coordinator's
    log watcher sees a dead consumer-facing service within one pass.
    One alert per outage; flapping reopens the window. None `addr` or
    None `installed` records nothing (the seams are unwired); False
    `installed` names the state and clears any prior outage silently.
    A probe failure reads as down, never a traceback; unreadable state
    warns and starts over, while a write failure warns and the pass
    continues. Reporting only: the unit restarts the server itself.
    """
    if addr is None or installed is None:
        return
    sender = send if send is not None else _dashboard_api_sender(err)
    if not installed:
        print(dashboardapi.render_state_line("not-installed"), file=err)
        if state_path is not None:
            try:
                dashboardapi.clear_state(state_path)
            except OSError as problem:
                print(f"korapy drive: cannot record dashboard api state: {problem}", file=err)
        return
    fetch = probe if probe is not None else dashboardapi.probe_health
    try:
        payload = fetch(addr, dashboardapi.READ_TIMEOUT_S)
    except Exception as problem:  # noqa: BLE001 - a probe failure is outage data, never a traceback
        status, detail, payload = "down", f"{problem}", None
    else:
        if isinstance(payload, dict):
            status, detail = "up", f"answers at {dashboardapi.format_addr(*addr)}"
        else:
            status, detail = "down", "health is not a JSON object"
    try:
        prior = dashboardapi.load_state(state_path) if state_path is not None else None
    except (OSError, dashboardapi.DashboardApiError) as problem:
        print(f"korapy drive: cannot record dashboard api state: {problem}", file=err)
        prior = None
    window = dashboardapi.resolve_alert_after_s(alert_after_s)
    down_s = None
    if status == "down" and isinstance(prior, dict):
        since = prior.get("down_since")
        if not isinstance(since, bool) and isinstance(since, (int, float)):
            down_s = max(0, now - since)
    if status == "up":
        down_s = None
    if status == "down" and down_s is None:
        down_s = 0
    print(dashboardapi.render_state_line(status, detail, down_s), file=err)
    new_state, event = dashboardapi.update(prior, status=status, at=now, alert_after_s=window)
    if state_path is not None:
        try:
            if new_state is None:
                dashboardapi.clear_state(state_path)
            else:
                dashboardapi.save_state(state_path, new_state)
        except OSError as problem:
            print(f"korapy drive: cannot record dashboard api state: {problem}", file=err)
    if event == "alert":
        sender(dashboardapi.render_alert(detail, down_s))
    elif event == "recovered" and isinstance(prior, dict):
        since = prior.get("down_since")
        span = (
            max(0, now - since)
            if isinstance(since, (int, float)) and not isinstance(since, bool)
            else 0
        )
        sender(dashboardapi.render_recovery(span))


def check_bucket_fits_allowance(*, capacity, allowance, reserve) -> str | None:
    """The fix line when the bucket cannot hold one pass, else None. Pure.

    A bucket smaller than one pass's allowance plus the agent reserve
    fails loop reads at the reserve, so the pass refuses to start
    instead of starving its later steps. The line names both settings
    and the minimum that fits, so the operator fixes it in one edit.
    """
    required = allowance + reserve
    if capacity >= required:
        return None
    return (
        f"github.bucket_capacity is {capacity:g} points, smaller than one pass needs "
        f"({allowance:g} drive.rest_max_calls plus the {reserve:g}-point agent reserve): "
        f"raise github.bucket_capacity to at least {required:g} "
        "or lower drive.rest_max_calls, then run `korapy drive` again"
    )


def _format_bucket_line(when, levels, capacity) -> str:
    """One pass-summary bucket line from plain data. Pure."""
    if isinstance(capacity, bool) or not isinstance(capacity, (int, float)):
        cap = "unknown"
    else:
        cap = f"{capacity:g}"
    parts = []
    for name in ("graphql", "core"):
        value = (levels or {}).get(name) if isinstance(levels, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            parts.append(f"{name} unknown/{cap}")
        else:
            parts.append(f"{name} {value:g}/{cap}")
    return f"korapy drive: bucket {when} " + " ".join(parts)


def _record_paused_starvation(*, log_path, state_path, reason, now, passes, renotify_s, send, err):
    """Append one paused pass line and fold it into the episode. Impure.

    A paused pass gates nothing, so the line carries the previous
    pass's numbers forward with the pause reason; the verdict judges
    the carried pressure, and a fleet paused while idle stays quiet.
    """
    previous = None
    if log_path is not None:
        lines = starve.read_pass_lines(log_path)
        previous = lines[-1] if lines else None
    line = starve.paused_line(previous, at=now, reason=reason)
    if log_path is not None:
        starve.append_pass_line(log_path, line)
    if state_path is None:
        return
    if log_path is not None:
        records = starve.read_pass_lines(log_path)
    else:
        records = [line]
    _update_starve_state(
        state_path,
        records,
        line=line,
        live=line["live"],
        cap=line["cap"],
        now=now,
        passes=passes,
        renotify_s=renotify_s,
        send=send,
        err=err,
    )


def live_occupants(live_set) -> set:
    """The distinct live occupants one pass counts. Pure.

    The one set behind the live totals the backfill room and the
    triage-release gate decide against, so the two never count
    different occupants: each live triple counts once.
    """
    return {tuple(entry) for entry in list(live_set or ())}


def backfill_free_slots(live_set, limits, driven) -> dict:
    """Free slots per driven project under its ceiling and the host cap. Pure.

    The one resolver for the backfill's slot reading: the claiming
    pass and the plan preview share it, so the preview names the
    same numbers the next pass would act on.
    """
    occupants = live_occupants(live_set)
    live_total = len(occupants)
    total_cap = getattr(limits, "total", None)
    ceilings = getattr(limits, "projects", None)
    if not isinstance(ceilings, dict):
        ceilings = {}
    free_slots = {}
    for project in driven or ():
        live_project = sum(1 for entry in occupants if list(entry)[:1] == [project])
        entry = ceilings.get(project)
        ceiling = entry.get("ceiling") if isinstance(entry, dict) else None
        free_slots[project] = backfill.free_slots(
            live_project, live_total, ceiling=ceiling, total_cap=total_cap
        )
    return free_slots


def backfill_candidates(items, *, driven, hold_label, hold_labels, area_configs):
    """`(tickets, open_keys, claimed)`: the pick inputs from store rows. Pure.

    The one assembly for the backfill's candidates: the claiming
    pass and the plan preview share it, so the preview judges the
    same rows the next pass would judge. `claimed` holds one entry
    per holder area per project (holders sharing an area count once
    each), so the release counts overlapping holders against the
    area limit exactly like the gate.
    """
    labels_by_project = hold_labels if isinstance(hold_labels, dict) else {}
    configs = area_configs if isinstance(area_configs, dict) else {}
    tickets = []
    open_keys = []
    for item in items or ():
        repo = getattr(item, "repo", "")
        project = driving_project(driven, repo)
        if not project:
            continue
        try:
            number = int(getattr(item, "number", 0))
        except (TypeError, ValueError):
            continue
        state = getattr(item, "state", "")
        title = getattr(item, "title", "")
        body = getattr(item, "body", "")
        if state == "open":
            open_keys.append(
                backfill.OpenTicket(
                    repo=repo,
                    number=number,
                    title=title if isinstance(title, str) else "",
                    body_hash=backfill.body_hash(body),
                )
            )
        if state != "open":
            continue
        label = labels_by_project.get(project, hold_label)
        if not isinstance(label, str) or not label:
            label = hold_label
        item_labels = getattr(item, "labels", None) or ()
        if label not in list(item_labels):
            continue
        label_priority = getattr(item, "priority", "")
        extra = getattr(item, "extra", None)
        prefix = configs.get(project, ("", True, False, 1, {}))[0]
        tickets.append(
            backfill.HeldTicket(
                project=project,
                repo=repo,
                number=number,
                priority=iface.priority_class(
                    list(item_labels),
                    label_priority if isinstance(label_priority, str) else "",
                    extra if isinstance(extra, dict) else None,
                ),
                labels=tuple(item_labels),
                areas=tuple(eligibility.area_paths(list(item_labels), prefix=prefix or "")),
                title=title if isinstance(title, str) else "",
                body_hash=backfill.body_hash(body),
                updated_at=getattr(item, "tracker_updated_at", 0.0),
                hold=label if isinstance(label, str) else "",
            )
        )
    claimed: dict = {}
    for item in items or ():
        if not getattr(item, "agent", ""):
            continue
        project = driving_project(driven, getattr(item, "repo", ""))
        if not project:
            continue
        prefix = configs.get(project, ("", True, False, 1, {}))[0]
        item_labels = getattr(item, "labels", None) or ()
        claimed.setdefault(project, []).extend(
            eligibility.area_paths(list(item_labels), prefix=prefix or "")
        )
    return tickets, open_keys, claimed


def proceeding_counts(gated) -> dict:
    """Proceeding rows per project: each takes one backfill slot. Pure.

    Every gated row with a verdict other than a skip (a fresh
    start, a research launch, a resume, a fix round or a review)
    will hold a slot, so the backfill counts each against the
    project's free slots instead of standing down for any of them.
    Rows without a project count nowhere. Only the pass's gated
    rows count here: a stuck-sweep restart keeps the slot its live
    unit already holds (counted through `live_set`), while reviving
    a claim whose unit is already gone can take one slot past the
    room, and that path answers to the restart budget, not to this
    count.
    """
    counts: dict = {}
    for row in gated or ():
        if getattr(row, "verdict", "") == "skip":
            continue
        project = getattr(row, "project", "")
        if not project:
            continue
        counts[project] = counts.get(project, 0) + 1
    return counts


def decide_backfill(
    items,
    *,
    gated,
    live_set,
    limits,
    driven,
    hold_label,
    hold_labels,
    area_configs,
    branch_green,
    config,
    used_today,
    area_errors=None,
):
    """`(found, free_slots, proceeding)`: one backfill decision. Pure reads.

    The decision the claiming pass releases through and the plan
    preview prints: same candidates, same slots, same proceeding
    counts, so the preview names what the next pass would do. Never
    releases. `area_errors` holds the unresolvable projects whose
    held tickets stay held naming it, failing closed like the gate.
    """
    free_slots = backfill_free_slots(live_set, limits, driven)
    tickets, open_keys, claimed = backfill_candidates(
        items,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        area_configs=area_configs,
    )
    proceeding = proceeding_counts(gated)
    branch_ok = branch_green if isinstance(branch_green, dict) else {}
    configs = area_configs if isinstance(area_configs, dict) else {}
    area_limits = {name: backfill.limit_parts(entry) for name, entry in configs.items()}
    found = backfill.pick(
        tickets,
        open_keys,
        config=config,
        free_slots=free_slots,
        proceeding=proceeding,
        branch_ok=branch_ok,
        claimed_areas=claimed,
        used_today=used_today,
        hold_label=hold_label,
        area_limits=area_limits,
        area_errors=area_errors,
    )
    return found, free_slots, proceeding


def backfill_ticket_context(
    *, registered, repo_map, driven, repo, rows, forge, day_path=None, today=None
):
    """`(project, free_slots, used_today, branch_ok, claimed_areas, prefix, limits)`.

    The read-only pass context one held ticket's backfill verdict
    reports through: the project driving `repo`, the free slots per
    project, today's used count, the branch reading for `repo`, the
    claimed areas of the ticket's project (one entry per holder
    area), its area prefix and its `(cap, caps)` area limits. Reads
    only (registry live set, admission limits, day count, branch
    forge, store rows); raises on anything unresolvable, and the
    caller reports the static verdict instead. Never the tracker,
    never a write.
    """
    mapping = driven if isinstance(driven, dict) else {}
    project = driving_project(mapping, repo)
    if not project:
        raise ValueError(f"no project drives {repo}")
    live_set = _default_live(registered, mapping=repo_map)
    limits, _ = _default_host_inputs(registered)
    free_slots = backfill_free_slots(live_set, limits, mapping)
    path = day_path if day_path is not None else drivestate.backfill_day_path()
    day = today if today is not None else drivestate._day_string(time.time())
    used_today = backfill.read_used(path, day)
    if forge is not None:
        branch_ok, _ = branch_green_map([repo], forge)
    else:
        branch_ok = {}
    configs, errors = area_configs_for(registered or [])
    if project in errors:
        raise ValueError(errors[project])
    prefix, _, _, cap, caps = configs.get(project, ("", True, False, 1, {}))
    claimed: list = []
    for row in rows or ():
        if not getattr(row, "agent", ""):
            continue
        if driving_project(mapping, getattr(row, "repo", "")) != project:
            continue
        row_labels = getattr(row, "labels", None) or ()
        claimed.extend(eligibility.area_paths(list(row_labels), prefix=prefix or ""))
    return project, free_slots, used_today, branch_ok, {project: claimed}, prefix, (cap, caps)


def plan_backfill_preview(
    *,
    store,
    out,
    err,
    now,
    gated,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    repo_map,
    driven,
    branch_green,
    config,
    day_path,
    today,
):
    """`(lines, doc)`: the read-only `--plan` backfill preview, or None.

    One `would release` line per ticket the next pass would release
    plus the summary line with the skip counts, or None when the
    preview is unavailable (the cause is already on `err`). Pure
    reads through the same resolvers as the claiming pass: the
    store rows, the host settings, the branch map the plan just
    read and the day count. Area misconfigurations fail per
    project like the claiming pass, so a bad project stays held
    naming it while a healthy one still previews its releases;
    the gate problems the plan prints already name each message,
    so the preview prints none itself. Never the tracker, never
    the journal, never a write.
    """
    ctx, fatal = _read_inputs(
        store,
        out,
        err,
        now=now,
        projects_fn=projects_fn,
        live=live,
        limits=limits,
        quotas=quotas,
        ledger=ledger,
        read_labels=read_labels,
        hold_label=hold_label,
        pool=pool,
        repo_map=repo_map,
    )
    if fatal is not None or ctx is None:
        return None
    items, registered, live_set, resolved_limits, resolved_hold_label, _, _, _, _ = ctx
    if day_path is not None and today is not None:
        try:
            used_today = backfill.read_used(day_path, today)
        except (backfill.BackfillError, OSError) as problem:
            print(f"korapy drive: backfill: cannot read the day count: {problem}", file=err)
            return None
    else:
        used_today = 0
    hold_labels, _ = hold_labels_for(registered)
    area_configs, area_errors = area_configs_for(registered)
    found, free_slots, proceeding = decide_backfill(
        items,
        gated=gated,
        live_set=live_set,
        limits=resolved_limits,
        driven=driven,
        hold_label=resolved_hold_label,
        hold_labels=hold_labels,
        area_configs=area_configs,
        branch_green=branch_green,
        config=config,
        used_today=used_today,
        area_errors=area_errors,
    )
    lines = []
    released_here: dict = {}
    for ticket in found.picked:
        already = released_here.get(ticket.project, 0)
        released_here[ticket.project] = already + 1
        have = free_slots.get(ticket.project, 0)
        rows = proceeding.get(ticket.project, 0)
        lines.append(
            f"backfill: preview: would release {ticket.repo}#{ticket.number} "
            f"class {ticket.priority} "
            f"{backfill.release_room_text(have, rows, already)}"
        )
    lines.append(
        backfill.summary_line(
            found,
            free_slots=free_slots,
            proceeding=proceeding,
            config=config,
            used_today=used_today,
            preview=True,
        )
    )
    doc = {
        "would_release": [
            {"project": ticket.project, "repo": ticket.repo, "number": ticket.number}
            for ticket in found.picked
        ],
        "summary": backfill.summary_event(
            found,
            free_slots=free_slots,
            proceeding=proceeding,
            config=config,
            used_today=used_today,
            released=0,
            at=now,
        ),
    }
    return lines, doc


def run_backfill(
    *,
    config,
    items,
    gated,
    live_set,
    limits,
    driven,
    hold_label,
    hold_labels,
    branch_green,
    area_configs,
    tracker_factory,
    backfill_path,
    today,
    now,
    out,
    err,
    note,
    area_errors=None,
) -> int:
    """Release held low tickets into the leftover slots. Impure.

    Returns the releases this pass made. Every pass that evaluates
    the backfill logs one summary line (held, released, the skip
    counts per reason, the free slots, the proceeding rows and the
    release room per project, the daily bound with its count) and
    journals the same decision as a `backfill-summary` event, even
    when it releases nothing, so a silent no-op never hides why.
    Released tickets unhold for the next pass; this pass never
    starts them, and the exit code never changes. Tracker and
    day-count failures warn on `err` and continue with the next
    ticket, so one bad repo never blocks the rest.
    """
    if config is None:
        return 0
    if backfill_path is not None and today is not None:
        try:
            used_today = backfill.read_used(backfill_path, today)
        except (backfill.BackfillError, OSError) as problem:
            print(f"korapy drive: backfill: cannot read the day count: {problem}", file=err)
            return 0
    else:
        used_today = 0
    found, free_slots, proceeding = decide_backfill(
        items,
        gated=gated,
        live_set=live_set,
        limits=limits,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        area_configs=area_configs,
        branch_green=branch_green,
        config=config,
        used_today=used_today,
        area_errors=area_errors,
    )
    print(
        backfill.summary_line(
            found,
            free_slots=free_slots,
            proceeding=proceeding,
            config=config,
            used_today=used_today,
        ),
        file=out,
    )

    def summarize(released):
        note(
            backfill.summary_event(
                found,
                free_slots=free_slots,
                proceeding=proceeding,
                config=config,
                used_today=used_today,
                released=released,
                at=now,
            )
        )

    if tracker_factory is None:
        print("korapy drive: backfill: no tracker factory, releases skipped", file=err)
        summarize(0)
        return 0
    released = 0
    released_here: dict = {}
    for ticket in found.picked:
        try:
            tracker = tracker_factory(ticket.repo)
        except KeyError:
            print(
                f"korapy drive: backfill: {ticket.repo}: no tracker for this repo, skipped",
                file=err,
            )
            continue
        already = released_here.get(ticket.project, 0)
        try:
            outcome = backfill.release(
                tracker,
                ticket.repo,
                ticket.number,
                hold_label=ticket.hold or hold_label,
                free_slots=free_slots.get(ticket.project, 0),
                proceeding=proceeding.get(ticket.project, 0),
                released_here=already,
            )
        except (iface.TrackerError, ValueError) as problem:
            print(
                f"korapy drive: backfill: cannot release {ticket.repo}#{ticket.number}: {problem}",
                file=err,
            )
            continue
        if outcome != "released":
            continue
        released += 1
        released_here[ticket.project] = already + 1
        have = free_slots.get(ticket.project, 0)
        rows = proceeding.get(ticket.project, 0)
        room = backfill.release_room_net(have, rows, already)
        print(
            f"backfill: released {ticket.repo}#{ticket.number} "
            f"{backfill.release_room_text(have, rows, already)}",
            file=out,
        )
        note(
            {
                "event": "backfill-release",
                "ticket": f"{ticket.repo}#{ticket.number}",
                "project": ticket.project,
                "free": free_slots.get(ticket.project, 0),
                "proceeding": proceeding.get(ticket.project, 0),
                "room": room,
                "at": now,
            }
        )
        if backfill_path is not None and today is not None:
            try:
                backfill.record_release(backfill_path, today)
            except (backfill.BackfillError, OSError) as problem:
                print(
                    f"korapy drive: backfill: cannot record the release: {problem}",
                    file=err,
                )
    for group in found.duplicate_groups:
        held_refs = sorted(
            {
                f"{ticket.repo}#{ticket.number}"
                for ticket in list(found.picked) + [row for row, _ in found.skipped]
                if group.key == (ticket.title, ticket.body_hash)
            }
        )
        if not held_refs:
            continue
        print(
            f"backfill: duplicate group {group.key[0]!r}: "
            f"{', '.join(group.refs)} stays held ({', '.join(held_refs)} held)",
            file=out,
        )
        note(
            {
                "event": "backfill-duplicates",
                "title": group.key[0],
                "refs": list(group.refs),
                "at": now,
            }
        )
    summarize(released)
    return released


def triage_release_keys(items, *, driven) -> list:
    """`(repo, number)` keys that may self-release, in sorted order. Pure.

    Open, internally owned rows carrying `needs-triage` in a driven
    repository: the only rows the self-release ever lists pulls for,
    so the extra listing stays bounded by the waiting triage pool.
    """
    union = _driven_union(driven)
    keys = set()
    for item in items or ():
        repo = getattr(item, "repo", "")
        if repo not in union:
            continue
        if getattr(item, "state", "") != "open":
            continue
        if getattr(item, "external", False):
            continue
        labels = getattr(item, "labels", None) or ()
        if iface.NEEDS_TRIAGE not in list(labels):
            continue
        try:
            number = int(getattr(item, "number", 0))
        except (TypeError, ValueError):
            continue
        keys.add((repo, number))
    return sorted(keys)


def triage_release_candidates(items, *, driven, hold_label, hold_labels, states, pulls_by_key):
    """The self-release candidates from store rows. Pure.

    One `TriageTicket` per open, internally owned `needs-triage` row
    in a driven repository: blockers read through the same stored
    `blocked_by` refs the gate refuses on, pulls read through the
    pass's linked-pull map (a missing entry reads as unreadable and
    fails closed), priority reads through the shared priority class,
    and the milestone reads through the shared milestone title. The
    ticket's age proxy is its last tracker update, the way the
    backfill orders by update time: the store carries no creation
    stamp.
    """
    labels_by_project = hold_labels if isinstance(hold_labels, dict) else {}
    by_pull = pulls_by_key if isinstance(pulls_by_key, dict) else {}
    tickets = []
    for item in items or ():
        repo = getattr(item, "repo", "")
        project = driving_project(driven, repo)
        if not project:
            continue
        try:
            number = int(getattr(item, "number", 0))
        except (TypeError, ValueError):
            continue
        if getattr(item, "state", "") != "open":
            continue
        if getattr(item, "external", False):
            continue
        item_labels = list(getattr(item, "labels", None) or ())
        if iface.NEEDS_TRIAGE not in item_labels:
            continue
        label = labels_by_project.get(project, hold_label)
        if not isinstance(label, str) or not label:
            label = hold_label
        extra = getattr(item, "extra", None)
        extra_map = extra if isinstance(extra, dict) else None
        label_priority = getattr(item, "priority", "")
        pulls = by_pull.get((repo, number))
        if pulls is None:
            has_open_pull = None
        else:
            try:
                has_open_pull = bool(eligibility.open_pulls(pulls))
            except TypeError:
                has_open_pull = None
        updated = getattr(item, "tracker_updated_at", 0.0)
        tickets.append(
            triagerelease.TriageTicket(
                project=project,
                repo=repo,
                number=number,
                labels=tuple(item_labels),
                priority=iface.priority_class(
                    item_labels,
                    label_priority if isinstance(label_priority, str) else "",
                    extra_map,
                ),
                has_open_blocker=blocked_refusal(item, states) is not None,
                has_open_pull=has_open_pull,
                milestone=milestone_title(extra_map),
                created_at=updated,
                updated_at=updated,
                hold=label if isinstance(label, str) else "",
            )
        )
    return tickets


def decide_triage_release(
    items,
    *,
    live_set,
    limits,
    driven,
    hold_label,
    hold_labels,
    pulls_by_key,
    config,
    used_today,
):
    """`(found, live_total, total_cap)`: one self-release decision. Pure reads.

    The decision the claiming pass releases through and the plan
    preview prints: same candidates, same live count, same cap, so
    the preview names what the next pass would do. Never releases.
    The live count is the distinct live triples the registry and the
    units report, the same occupants admission counts.
    """
    live_total = len(live_occupants(live_set))
    total_cap = getattr(limits, "total", None)
    states = {}
    for item in items or ():
        try:
            states[(item.repo, int(item.number))] = item.state
        except (TypeError, ValueError, AttributeError):
            continue
    tickets = triage_release_candidates(
        items,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        states=states,
        pulls_by_key=pulls_by_key,
    )
    found = triagerelease.pick(
        tickets,
        config=config,
        live_total=live_total,
        total_cap=total_cap,
        used_today=used_today,
        hold_label=hold_label,
    )
    return found, live_total, total_cap


def plan_triage_release_preview(
    *,
    store,
    out,
    err,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    repo_map,
    driven,
    index_for,
    pulls_max_calls,
    pulls_calls,
    claims_by_key,
    config,
    day_path,
    today,
):
    """`(lines, doc)`: the read-only `--plan` self-release preview, or None.

    One `would release` line per ticket the next pass would release
    plus the summary line with the skip counts, or None when the
    preview is unavailable (the cause is already on `err`). Pure
    reads through the same resolvers as the claiming pass: the store
    rows, the host settings and the day count. Linked pulls list
    read-only through the shared per-repo index, capped by the
    remaining pulls budget, the way the gate caps its own listing.
    Never the tracker write seam, never the journal, never a write.
    """
    ctx, fatal = _read_inputs(
        store,
        out,
        err,
        now=now,
        projects_fn=projects_fn,
        live=live,
        limits=limits,
        quotas=quotas,
        ledger=ledger,
        read_labels=read_labels,
        hold_label=hold_label,
        pool=pool,
        repo_map=repo_map,
    )
    if fatal is not None or ctx is None:
        return None
    items, registered, live_set, resolved_limits, resolved_hold_label, _, _, _, _ = ctx
    if day_path is not None and today is not None:
        try:
            used_today = triagerelease.read_used(day_path, today)
        except (triagerelease.TriageReleaseError, OSError) as problem:
            print(f"korapy drive: triage-release: cannot read the day count: {problem}", file=err)
            return None
    else:
        used_today = 0
    hold_labels, _ = hold_labels_for(registered)
    keys = triage_release_keys(items, driven=driven) if config.enabled else []
    pulls_by_key: dict = {}
    if keys and index_for is not None:
        budget = max(0, sync._pulls_budget(pulls_max_calls) - (pulls_calls or 0))
        if budget <= 0:
            print(
                "korapy drive: triage-release: pulls lookup limited, unlisted tickets stay waiting",
                file=err,
            )
        else:
            try:
                pulls_by_key, _, limited = linked_pulls_map(
                    keys,
                    index_for,
                    max_calls=budget,
                    claims_by_key=claims_by_key,
                    now=now,
                )
            except TypeError as problem:
                print(
                    f"korapy drive: triage-release: cannot list pulls: {problem}",
                    file=err,
                )
                return None
            if limited:
                print(
                    "korapy drive: triage-release: pulls lookup limited, "
                    "unlisted tickets stay waiting",
                    file=err,
                )
    found, live_total, total_cap = decide_triage_release(
        items,
        live_set=live_set,
        limits=resolved_limits,
        driven=driven,
        hold_label=resolved_hold_label,
        hold_labels=hold_labels,
        pulls_by_key=pulls_by_key,
        config=config,
        used_today=used_today,
    )
    lines = []
    for ticket in found.picked:
        lines.append(
            f"triage-release: preview: would release {ticket.repo}#{ticket.number} "
            f"priority {ticket.priority}"
        )
    lines.append(
        triagerelease.summary_line(
            found,
            live_total=live_total,
            total_cap=total_cap,
            config=config,
            used_today=used_today,
            preview=True,
        )
    )
    doc = {
        "would_release": [
            {"project": ticket.project, "repo": ticket.repo, "number": ticket.number}
            for ticket in found.picked
        ],
        "summary": triagerelease.summary_event(
            found,
            live_total=live_total,
            total_cap=total_cap,
            config=config,
            used_today=used_today,
            released=0,
            at=now,
        ),
    }
    return lines, doc


def run_triage_release(
    *,
    config,
    items,
    live_set,
    limits,
    driven,
    hold_label,
    hold_labels,
    pulls_by_key,
    index_for,
    pulls_max_calls,
    pulls_calls,
    claims_by_key,
    tracker_factory,
    triage_path,
    today,
    now,
    out,
    err,
    note,
) -> int:
    """Release waiting needs-triage tickets into spare capacity. Impure.

    Returns the releases this pass made. Every pass that evaluates
    the self-release logs one summary line (waiting, released, the
    skip counts per reason, the live count with the threshold and the
    cap, and the daily bound with its count) and journals the same
    decision as a `triage-release-summary` event, even when it
    releases nothing, so a silent no-op never hides why. Released
    tickets become startable on the next pass; this pass never starts
    them, and the exit code never changes. Tracker failures warn on
    `err` and continue with the next ticket, so one bad repo never
    blocks the rest; a day-count write failure stops the pass's
    releases instead, so a filesystem error never releases past the
    daily bound uncounted.
    """
    if config is None:
        return 0
    if triage_path is not None and today is not None:
        try:
            used_today = triagerelease.read_used(triage_path, today)
        except (triagerelease.TriageReleaseError, OSError) as problem:
            print(
                f"korapy drive: triage-release: cannot read the day count: {problem}",
                file=err,
            )
            return 0
    else:
        used_today = 0
    keys = triage_release_keys(items, driven=driven)
    merged = dict(pulls_by_key or {})
    missing = [key for key in keys if key not in merged]
    if config.enabled and missing and index_for is not None:
        budget = max(0, sync._pulls_budget(pulls_max_calls) - (pulls_calls or 0))
        if budget > 0:
            try:
                extra, _, limited = linked_pulls_map(
                    missing,
                    index_for,
                    max_calls=budget,
                    claims_by_key=claims_by_key,
                    now=now,
                )
            except TypeError as problem:
                print(
                    f"korapy drive: triage-release: cannot list pulls: {problem}",
                    file=err,
                )
                return 0
            merged.update(extra)
            if limited:
                print(
                    "korapy drive: triage-release: pulls lookup limited, "
                    "unlisted tickets stay waiting",
                    file=err,
                )
    found, live_total, total_cap = decide_triage_release(
        items,
        live_set=live_set,
        limits=limits,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        pulls_by_key=merged,
        config=config,
        used_today=used_today,
    )
    print(
        triagerelease.summary_line(
            found,
            live_total=live_total,
            total_cap=total_cap,
            config=config,
            used_today=used_today,
        ),
        file=out,
    )

    def summarize(released):
        note(
            triagerelease.summary_event(
                found,
                live_total=live_total,
                total_cap=total_cap,
                config=config,
                used_today=used_today,
                released=released,
                at=now,
            )
        )

    if tracker_factory is None:
        print("korapy drive: triage-release: no tracker factory, releases skipped", file=err)
        summarize(0)
        return 0
    released = 0
    for ticket in found.picked:
        try:
            tracker = tracker_factory(ticket.repo)
        except KeyError:
            print(
                f"korapy drive: triage-release: {ticket.repo}: no tracker for this repo, skipped",
                file=err,
            )
            continue
        live_here = live_total + released
        try:
            outcome = triagerelease.release(
                tracker,
                ticket.repo,
                ticket.number,
                live_total=live_here,
                below=config.below,
            )
        except (iface.TrackerError, ValueError) as problem:
            print(
                f"korapy drive: triage-release: cannot release "
                f"{ticket.repo}#{ticket.number}: {problem}",
                file=err,
            )
            continue
        if outcome != "released":
            continue
        released += 1
        print(
            f"triage-release: released {ticket.repo}#{ticket.number} "
            f"priority {ticket.priority} "
            f"with {live_here} live agents (acts below {config.below})",
            file=out,
        )
        note(
            {
                "event": "triage-release",
                "ticket": f"{ticket.repo}#{ticket.number}",
                "project": ticket.project,
                "priority": ticket.priority,
                "live": live_here,
                "below": config.below,
                "at": now,
            }
        )
        if triage_path is not None and today is not None:
            try:
                triagerelease.record_release(triage_path, today)
            except (triagerelease.TriageReleaseError, OSError) as problem:
                print(
                    f"korapy drive: triage-release: cannot record the release: {problem}",
                    file=err,
                )
                break
    summarize(released)
    return released


def _launching_pass(
    store,
    out,
    err,
    *,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    tracker_factory,
    operators,
    launcher,
    host,
    stale_after,
    present_agents,
    live_units,
    gone_s,
    agent_states,
    stale_s,
    stop_unit,
    restarter,
    restarts_path,
    stuck_project,
    agent_roles=None,
    agent_tickets=None,
    finished_for=None,
    journal_path=None,
    day_path=None,
    max_starts=None,
    hub_epoch_of=None,
    hub=None,
    repo_map=None,
    review_reader=None,
    index_for=None,
    pulls_max_calls=None,
    rest_budget=None,
    driven,
    quota_refresh_after_s=None,
    quota_load_reader=None,
    merge_run=None,
    merge_auto=None,
    reprompt_resume=None,
    reprompt_run=None,
    reprompt_resolve=None,
    reprompt_sessions_root=None,
    comments_for=None,
    record_event=None,
    clock=None,
    branch_green=None,
    forge=None,
    branch_green_cache=None,
    held_worktrees=None,
    reclaim_make_remove=None,
    reclaim_remove_image=None,
    reclaim_scan=None,
    reclaim_list_images=None,
    reclaim_list_containers=None,
    reclaim_resolve_tags=None,
    reclaim_entries_fn=None,
    reclaim_live_fn=None,
    reclaim_list_worktrees=None,
    reclaim_worktrees_setting=None,
    reclaim_max_paths=None,
    reclaim_every_s=None,
    reclaim_state_path=None,
    reclaim_gc_plan=None,
    reclaim_pr_index_fn=None,
    reclaim_git_run=None,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    starve_log=None,
    starve_state=None,
    starve_send=None,
    starve_passes=None,
    starve_renotify_s=None,
    project_order=None,
    project_budgets=None,
    read_starvation_path=None,
    pacer_starvation_path=None,
    backfill_config=None,
    backfill_day_path=None,
    backfill_today=None,
    triage_release_config=None,
    triage_release_day_path=None,
    triage_release_today=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    answered_max_age_s=None,
    labels_tracker_factory=None,
    push_notices=None,
    push_notice_state_path=None,
    resume_worktree_of=None,
    resume_git_run=None,
    review_tip_of=None,
    no_checks_grace_s=None,
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
) -> int:
    """One claiming pass: sync, release, gate, claim, launch, merge, mirror, print.

    Journal and day-count writes are crash-safe: every journal event
    hits the file as it happens, each launch takes its day-count unit
    just before it runs (returned when the launch fails), and an
    unexpected exception still closes the pass with a `pass_end`
    carrying the usage error (exit 4) and the orphan releases so far,
    so a pass cut at any point is safe to re-run. An interrupt or
    interpreter exit (`BaseException`) closes the pass the same way
    and is then re-raised, so exit semantics are preserved.
    """
    wall = time.time if clock is None else clock
    start_wall = wall()
    journal = _LiveEvents(journal_path, err) if journal_path is not None else None
    if journal is not None:
        try:
            log_event(journal_path, {"event": "pass_start", "at": now, "host": host or ""})
        except OSError as problem:
            print(f"korapy drive: cannot write the journal: {problem}", file=err)
    try:
        return _launching_pass_body(
            store,
            out,
            err,
            now=now,
            projects_fn=projects_fn,
            live=live,
            limits=limits,
            quotas=quotas,
            ledger=ledger,
            read_labels=read_labels,
            hold_label=hold_label,
            pool=pool,
            tracker_factory=tracker_factory,
            operators=operators,
            launcher=launcher,
            host=host,
            stale_after=stale_after,
            present_agents=present_agents,
            live_units=live_units,
            gone_s=gone_s,
            agent_states=agent_states,
            stale_s=stale_s,
            stop_unit=stop_unit,
            restarter=restarter,
            restarts_path=restarts_path,
            stuck_project=stuck_project,
            agent_roles=agent_roles,
            agent_tickets=agent_tickets,
            finished_for=finished_for,
            journal=journal,
            wall=wall,
            start_wall=start_wall,
            day_path=day_path,
            max_starts=max_starts,
            hub_epoch_of=hub_epoch_of,
            hub=hub,
            repo_map=repo_map,
            review_reader=review_reader,
            index_for=index_for,
            pulls_max_calls=pulls_max_calls,
            rest_budget=rest_budget,
            driven=driven,
            quota_refresh_after_s=quota_refresh_after_s,
            quota_load_reader=quota_load_reader,
            merge_run=merge_run,
            merge_auto=merge_auto,
            reprompt_resume=reprompt_resume,
            reprompt_run=reprompt_run,
            reprompt_resolve=reprompt_resolve,
            reprompt_sessions_root=reprompt_sessions_root,
            comments_for=comments_for,
            record_event=record_event,
            branch_green=branch_green,
            forge=forge,
            branch_green_cache=branch_green_cache,
            held_worktrees=held_worktrees,
            reclaim_make_remove=reclaim_make_remove,
            reclaim_remove_image=reclaim_remove_image,
            reclaim_scan=reclaim_scan,
            reclaim_list_images=reclaim_list_images,
            reclaim_list_containers=reclaim_list_containers,
            reclaim_resolve_tags=reclaim_resolve_tags,
            reclaim_entries_fn=reclaim_entries_fn,
            reclaim_live_fn=reclaim_live_fn,
            reclaim_list_worktrees=reclaim_list_worktrees,
            reclaim_worktrees_setting=reclaim_worktrees_setting,
            reclaim_max_paths=reclaim_max_paths,
            reclaim_every_s=reclaim_every_s,
            reclaim_state_path=reclaim_state_path,
            reclaim_gc_plan=reclaim_gc_plan,
            reclaim_pr_index_fn=reclaim_pr_index_fn,
            reclaim_git_run=reclaim_git_run,
            load_per_cpu=load_per_cpu,
            max_load_factor=max_load_factor,
            unknown_passes=unknown_passes,
            max_unknown_passes=max_unknown_passes,
            starve_log=starve_log,
            starve_state=starve_state,
            starve_send=starve_send,
            starve_passes=starve_passes,
            starve_renotify_s=starve_renotify_s,
            project_order=project_order,
            project_budgets=project_budgets,
            read_starvation_path=read_starvation_path,
            pacer_starvation_path=pacer_starvation_path,
            backfill_config=backfill_config,
            backfill_day_path=backfill_day_path,
            backfill_today=backfill_today,
            triage_release_config=triage_release_config,
            triage_release_day_path=triage_release_day_path,
            triage_release_today=triage_release_today,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            worker_resume_state_path=worker_resume_state_path,
            answered_max_age_s=answered_max_age_s,
            labels_tracker_factory=labels_tracker_factory,
            push_notices=push_notices,
            push_notice_state_path=push_notice_state_path,
            resume_worktree_of=resume_worktree_of,
            resume_git_run=resume_git_run,
            review_tip_of=review_tip_of,
            no_checks_grace_s=no_checks_grace_s,
            refused_resumes=refused_resumes,
            refused_backoff_max_s=refused_backoff_max_s,
            refused_state_path=refused_state_path,
        )
    except BaseException as problem:
        print(f"korapy drive: pass failed: {problem}", file=err)
        if journal is not None:
            journal.append(
                _pass_end_entry(
                    journal,
                    at=wall(),
                    code=USAGE,
                    started=sum(
                        1
                        for entry in journal
                        if entry.get("event") == "restart"
                        or (entry.get("event") == "start" and entry.get("kind") != "resume")
                    ),
                    skipped=drivestate.skipped_by_reason(journal),
                    released=_orphan_release_count(journal),
                    start_wall=start_wall,
                )
            )
        if isinstance(problem, Exception):
            return USAGE
        raise


def _pass_status_live(
    claims, registered, *, now, live_units, gone_s, agent_states, agent_tickets, repo_map
):
    """`(live, note)`: which `claims` the claiming pass's Status step counts as live.

    Production (`gone_s` None, no injected `live_units`) reads through
    `production_status_live_keys`, the board sweep's own resolver, so
    a claim with a live unit and no live registry entry derives
    Claimed in both. The units are listed here for Status alone: the
    pass lists them again after the sync for orphan recovery, so what
    it releases or stops never rests on this earlier read. Injected
    inputs are used as given, and a caller with no registry inputs
    keeps liveness unknown (None). Bad settings fall back to the
    registry inputs without a note: the later read in the same pass
    reports them and ends it with the usage error.
    """
    if gone_s is None and live_units is None and (agent_states, agent_tickets) != (None, None):
        try:
            return production_status_live_keys(
                registered,
                claims,
                now=now,
                mapping=repo_map,
                agent_states=agent_states,
                agent_tickets=agent_tickets,
                read_orphans=production_orphan_inputs,
            )
        except settings.SettingsError:
            pass
    live = status_live_keys(
        claims, live_units=live_units, agent_states=agent_states, agent_tickets=agent_tickets
    )
    return live, None


def _launching_pass_body(
    store,
    out,
    err,
    *,
    now,
    projects_fn,
    live,
    limits,
    quotas,
    ledger,
    read_labels,
    hold_label,
    pool,
    tracker_factory,
    operators,
    launcher,
    host,
    stale_after,
    present_agents,
    live_units,
    gone_s,
    agent_states,
    stale_s,
    stop_unit,
    restarter,
    restarts_path,
    stuck_project,
    agent_roles=None,
    agent_tickets=None,
    finished_for=None,
    journal=None,
    wall,
    start_wall,
    day_path=None,
    max_starts=None,
    hub_epoch_of=None,
    hub=None,
    repo_map=None,
    review_reader=None,
    index_for=None,
    pulls_max_calls=None,
    rest_budget=None,
    driven,
    quota_refresh_after_s=None,
    quota_load_reader=None,
    merge_run=None,
    merge_auto=None,
    reprompt_resume=None,
    reprompt_run=None,
    reprompt_resolve=None,
    reprompt_sessions_root=None,
    comments_for=None,
    record_event=None,
    branch_green=None,
    forge=None,
    branch_green_cache=None,
    held_worktrees=None,
    reclaim_make_remove=None,
    reclaim_remove_image=None,
    reclaim_scan=None,
    reclaim_list_images=None,
    reclaim_list_containers=None,
    reclaim_resolve_tags=None,
    reclaim_entries_fn=None,
    reclaim_live_fn=None,
    reclaim_list_worktrees=None,
    reclaim_worktrees_setting=None,
    reclaim_max_paths=None,
    reclaim_every_s=None,
    reclaim_state_path=None,
    reclaim_gc_plan=None,
    reclaim_pr_index_fn=None,
    reclaim_git_run=None,
    load_per_cpu=None,
    max_load_factor=None,
    unknown_passes=0,
    max_unknown_passes=None,
    starve_log=None,
    starve_state=None,
    starve_send=None,
    starve_passes=None,
    starve_renotify_s=None,
    project_order=None,
    project_budgets=None,
    read_starvation_path=None,
    pacer_starvation_path=None,
    backfill_config=None,
    backfill_day_path=None,
    backfill_today=None,
    triage_release_config=None,
    triage_release_day_path=None,
    triage_release_today=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    answered_max_age_s=None,
    labels_tracker_factory=None,
    push_notices=None,
    push_notice_state_path=None,
    resume_worktree_of=None,
    resume_git_run=None,
    review_tip_of=None,
    no_checks_grace_s=None,
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
) -> int:
    """One claiming pass: sync, release, gate, claim, launch, merge, mirror, print.

    Reviewed-claim release and orphan recovery run on store, registry
    and unit state right after the sync, so freed rows gate as unclaimed
    in the same pass. Finished worker claims are kept for the reviewer
    takeover instead of released. In hub mode the pass first reconciles with the hub
    (fetch, fence the stale, re-adopt the live), so fencing lands before
    any new proposal; a dead hub skips every claim-needing candidate and
    exits 3 while resumes, the stuck sweep's skips, and the mirror
    drain continue. A unit listing failure skips recovery only: the
    pass continues, since a claim the pass cannot prove dead is left
    held. A tracker outage aborts the sync step only: prior rows and the
    old cursor stand, and the pass continues on store data. A read the
    tracker answers with a validation rejection is refused, not
    unreachable: its line is reported and the pass continues on store
    data. A claim whose stale row cannot be re-read live fails closed
    instead. A repo whose sync step failed keeps unverified rows, and
    the orphan, reviewed-claim and stuck steps refuse those rows with
    one line per claim-holding repo, claims kept (a repo whose sync
    never ran because a budget ran out names the spent budget instead
    of a failed sync), while the other repos still decide.
    The stuck
    sweep restarts or gives up on managed claims the registry has lost,
    after the fresh claims launch; restarts never spend the day budget.
    The mirror drains whatever the
    outbox holds, old backlog and new claims alike; what it cannot push
    stays queued for the next healthy pass. A pass that synced nothing
    at all exits 3 on tracker failures, 1 when the only failures are
    refused reads, and 4 when only corrupt stored rows failed; a pass
    that launched nothing because the service
    manager was unreachable exits 3 too. The stuck sweep re-checks
    row eligibility before restarting (a held, closed, externally owned,
    needs-decision or withdrawn row is released, never restarted).
    When `journal` is set, the
    pass appends its start, every start, skip, release, restart,
    give-up and reclaim, and its end with verdict counts, each hitting
    the file as it happens; a journal write failure
    warns and the pass continues. `wall` (never None: the wrapper
    resolves `clock`) stamps `pass_end` and measures its `duration_s`
    off the same clock; every other journal stamp stays on `now`, the
    pass's frozen clock. When `day_path` and `max_starts` are
    set, at most the remaining fresh starts launch and the pass ends
    with exit 1 once the cap stops a start; only `start` and `research`
    launches count (resumes, fixes, reviews and restarts stay exempt),
    0 disables the cap, and a negative value is a usage error (exit 4).
    Each counted launch takes its day-count unit just before it runs
    and a failed launch gives its unit back, so a crash still leaves
    the starts counted; a capped pass also prints one summary line
    naming the held count, the count and the cap. `hub` is the injected hub facade
    (built CLI-side: `drive` never names the hub module); None means
    single-host, zero hub calls. A facade with an empty host id is
    refused with the usage error (exit 4): a host that cannot name
    itself must never reconcile. `repo_map` is the pass's one
    per-project short-to-tracker map, threaded to the admission live
    set and to orphan recovery. `driven` ({project name: tracker repos it
    drives}, through the one `driven_repos` resolver; required, and
    an empty mapping drives nothing) keeps candidate selection, the
    claim path and the stuck sweep on each project's own
    repositories; a foreign row reaching the claim path refuses the
    pass with exit 4 naming the repo.
    `quota_refresh_after_s` re-reads every provider
    whose ledger entry is older than that many seconds through the
    reader seam at the start of the pass, before the sync, once per
    pass, so admission and the dashboard see a fresh ledger even when
    the sync fails; with none no reader runs, exactly as before.
    Failures record like the `quota refresh` verb and print
    one line each, and never change the exit code.
    `quota_load_reader` builds the readers (None loads them the way
    the verb does); the refreshed ledger persists through the ledger
    lock only when the pass loaded it itself, never over an injected
    one. `index_for` (None builds rows with no pulls) feeds the pass's
    one linked-pull map, shared by the eligibility and gate rows; the
    map lists each fetchable ticket's repository once, and
    `pulls_max_calls` (None reads the `drive.pulls_max_calls` host
    setting) caps the listing calls. A capped pass prints "pulls
    lookup limited" and refuses the unchecked starts; the summary line
    counts the listing calls. `rest_budget` (None spends uncapped and
    prints nothing) caps the pass's REST calls through its trackers;
    the pass prints its spend, and a pass past its budget stops its
    loop reads early while the rest carries to the next pass; a pass
    that syncs nothing past its budget exits 1, like the pulls cap.
    `project_budgets` (None syncs uncapped exactly as before) is
    `{project name: RestBudget}` slicing that allowance between
    projects in `project_order` (None reads name order): a project
    whose slice is spent skips its remaining repos quietly, a repo
    that spends the slice mid-sync collapses its spent lines instead
    of failing, a repo the shared bucket refuses collapses the same
    way, and the pass prints one line per starved project.
    `read_starvation_path` (None records nothing and boosts nothing)
    persists the per-project read-starvation record the next pass
    serves first and the doctor reads; `pacer_starvation_path` (None
    records nothing) persists the machine-wide pacer-starvation
    record the doctor's `pacer-starvation` row reads, judged over
    `starve_passes` consecutive passes. The pass prints the bucket
    level before and after the sync, and refuses to start (exit 4)
    when `github.bucket_capacity` cannot hold the pass allowance
    plus the agent reserve.
    `merge_run` (None merges nothing) feeds
    the auto-merge step: after the mirror drain, the pass attempts at
    most one merge for the first candidate the gate's rows already
    name (an open row with exactly one open linked pull and an
    approving record), and logs the merge, every blocking row, or the
    reason the attempt never evaluated, without changing the exit
    code. The seam takes the candidate and returns a `MergeOutcome`;
    it owns the serialized merge path and its errors, so the drive
    never imports the forge and host read paths stay forge-free.
    Candidate selection reads no forge data, so a pass with no
    candidate costs zero GitHub calls. `merge_auto` (None resolves
    each project's own `merge.auto` setting, failing closed on
    unreadable config; a bool applies pass-wide; a mapping is a
    per-project allowlist) is the kill switch: false keeps today's
    report-ready behavior and merges nothing.
    counts the listing calls. `comments_for` (None settles no research
    row) reads one finished research ticket's comment bodies for the
    research finish, through the pass's one comment map; with none
    those rows keep their claims. The same map feeds the answer
    settlement, which closes the answered no-code tickets through
    their trackers and resumes the rest on the same holder: closed
    keys leave the pass rows and resumed keys join the live set
    before gating, so the freed area opens and the resumed lane
    holds within the same pass. A close refused past the answered
    window hands the ticket back with `needs-decision`, so the next
    pass lists it as a decision again. `record_event` reports each answered
    finding as `(project, repo, number, findings)` for the dashboard
    attention; with none the finding still lands as a comment and a
    label, only the event is missing.
    After orphan recovery the pass runs the hygiene reclaim sweep when
    it is wired (every `reclaim_*` seam set) and due: a pass that freed
    or released a ticket reclaims at once, otherwise the sweep runs
    once the stamp in `reclaim_state_path` is older than
    `reclaim_every_s` (None reads `reclaim.every_s`; the first pass
    with no stamp sweeps). The sweep plans every driven ops root's
    hygiene rules and applies at most `reclaim_max_paths` safe rows
    (None reads `reclaim.max_paths`; zero disables the sweep),
    reusing the `disk` plan proof with re-verification at removal;
    removals print one line each and journal a `reclaim` event. A
    skipped or failed sweep never changes the exit code.
    """
    # `journal` is None or the live list: every append hits the file at
    # once, so a crash keeps whatever the pass journaled so far.
    released = 0

    def note(entry):
        if journal is not None:
            journal.append(entry)

    def finish(code, started=0, skipped=None):
        from korapy.github import budget as ghbudget
        from korapy.github import gh as ghmod

        if project_budgets:
            summed = _summed_budget(project_budgets)
            print(
                f"korapy drive: REST spend {summed.spent} call(s) (cap {summed.max_calls})",
                file=err,
            )
        elif rest_budget is not None:
            print(
                f"korapy drive: REST spend {rest_budget.spent} call(s) "
                f"(cap {rest_budget.max_calls})",
                file=err,
            )
            if rest_budget.exhausted:
                print(
                    "korapy drive: rest budget spent, stopping early; "
                    "the rest carries to the next pass",
                    file=err,
                )
        try:
            end_capacity = ghmod.bucket_capacity()
        except (settings.SettingsError, ValueError):
            end_capacity = None
        print(_format_bucket_line("end", ghbudget.bucket_levels(), end_capacity), file=err)
        if journal is not None:
            journal.append(
                _pass_end_entry(
                    journal,
                    at=wall(),
                    code=code,
                    started=started,
                    skipped=skipped or {},
                    released=released,
                    start_wall=start_wall,
                )
            )
        return code

    if quota_refresh_after_s is not None:
        if pool is None:
            try:
                pool = accounts.providers()
            except accounts.AccountsError as problem:
                print(f"korapy drive: {problem}", file=err)
                return finish(USAGE)
        if pool:
            loader = quota_load_reader if quota_load_reader is not None else accounts.load_reader
            quota_results: dict = {}
            if ledger is None:

                def _quota_change(stored):
                    updated, seen = refresh_stale(
                        pool,
                        stored,
                        now,
                        refresh_after_s=quota_refresh_after_s,
                        load_reader=loader,
                    )
                    quota_results.update(seen)
                    return updated if seen else None

                try:
                    ledger = quota_ledger.update(_quota_change)
                except (quota_ledger.LedgerError, OSError) as problem:
                    print(f"korapy drive: cannot refresh quota ({problem})", file=err)
            else:
                try:
                    ledger, seen = refresh_stale(
                        pool,
                        ledger,
                        now,
                        refresh_after_s=quota_refresh_after_s,
                        load_reader=loader,
                    )
                except Exception as problem:  # noqa: BLE001 - quota never stops the pass
                    print(f"korapy drive: cannot refresh quota ({problem})", file=err)
                else:
                    quota_results.update(seen)
            for name, (ok, detail) in quota_results.items():
                if not ok:
                    print(f"korapy drive: quota {name}: {detail}", file=err)
    from korapy.github import budget as ghbudget
    from korapy.github import gh as ghmod

    try:
        bucket_capacity = ghmod.bucket_capacity()
    except (settings.SettingsError, ValueError) as problem:
        print(f"korapy drive: {problem}", file=err)
        return finish(USAGE)
    if project_budgets is not None:
        read_allowance = _summed_budget(project_budgets).max_calls
    elif rest_budget is not None:
        read_allowance = rest_budget.max_calls
    else:
        try:
            read_allowance = settings.load(root=None)["drive.rest_max_calls"]
        except (settings.SettingsError, KeyError, TypeError):
            # Unreadable or sparse settings (a test double carrying
            # only the keys it fakes): the gate falls back to the
            # default instead of breaking the pass, the way the
            # pulls cap does; the settings layer itself reports a
            # genuinely broken file at its own gate.
            read_allowance = DEFAULT_REST_MAX_CALLS
    gate_fix = check_bucket_fits_allowance(
        capacity=bucket_capacity,
        allowance=read_allowance,
        reserve=ghmod.LOOP_RESERVE_POINTS,
    )
    if gate_fix is not None:
        print(f"korapy drive: {gate_fix}", file=err)
        return finish(USAGE)
    bucket_start = ghbudget.bucket_levels()
    print(_format_bucket_line("start", bucket_start, bucket_capacity), file=err)
    read_starved: dict = {}
    pacer_hits: list = []
    budget_skipped: set = set()
    sync_order = None
    if project_budgets is not None:
        starred = (
            _starved_first_names(read_starvation_path) if read_starvation_path is not None else []
        )
        stated = list(project_order) if project_order is not None else sorted(driven or {})
        sync_order = ordered_projects(stated, starved_first=starred)
        if sync_order:
            print(f"korapy drive: sync order: {', '.join(sync_order)}", file=err)
    try:
        sync_projects = (projects_fn or projects.load_all)()
    except projects.ProjectsError:
        # The read-inputs step below reports a projects failure as a
        # usage error; the board sync degrades to the default hold
        # label meanwhile instead of failing the pass twice.
        sync_projects = ()
    sync_hold_labels, _ = hold_labels_for(sync_projects)
    try:
        sync_live, live_note = _pass_status_live(
            store.claims_all(),
            sync_projects,
            now=now,
            live_units=live_units,
            gone_s=gone_s,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            repo_map=repo_map,
        )
    except (board.StoreError, sqlite3.Error):
        # An unreadable claim table degrades the board step to
        # unknown liveness instead of failing the pass: the per-repo
        # reads below surface the corruption as store lines.
        sync_live, live_note = None, None
    if live_note is not None:
        print(f"korapy drive: {live_note}", file=err)
    try:
        (
            seen,
            sync_errors,
            sync_store_errors,
            sync_refused,
            sync_adopt_errors,
            sync_status_errors,
            sync_adopted,
            sync_written,
            sync_audit_errors,
            sync_failed,
        ) = sync_all(
            store,
            tracker_factory,
            operators=operators,
            now=now,
            pulls_max_calls=pulls_max_calls,
            live=sync_live,
            hold_labels=sync_hold_labels,
            hold_label=hold_label,
            rest_budget=rest_budget,
            driven=driven if project_budgets is not None else None,
            project_order=sync_order,
            project_budgets=project_budgets,
            starved=read_starved if project_budgets is not None else None,
            pacer_starved=pacer_hits,
            budget_skipped=budget_skipped,
        )
    except board.StoreError as problem:
        print(f"korapy drive: {problem}", file=err)
        return finish(USAGE)
    except sqlite3.Error as problem:
        print(f"korapy drive: cannot read the store: {problem}", file=err)
        return finish(USAGE)
    for line in (
        sync_errors
        + sync_store_errors
        + sync_refused
        + sync_adopt_errors
        + sync_status_errors
        + list(sync_audit_errors)
    ):
        print(f"korapy drive: {line}", file=err)
    if project_budgets is not None:
        _record_read_starvation(
            read_starvation_path,
            read_starved,
            now=now,
            passes=starve.resolve_passes(starve_passes),
            err=err,
        )
        for name in sync_order or ():
            if name in read_starved:
                print(
                    f"korapy drive: project {name} starved of GitHub reads "
                    f"({read_starved[name]} repos carry to the next pass)",
                    file=err,
                )
    _record_pacer_starvation(
        pacer_starvation_path,
        bool(pacer_hits),
        now=now,
        passes=starve.resolve_passes(starve_passes),
        err=err,
    )
    if pacer_hits:
        print(
            "korapy drive: "
            f"{len(pacer_hits)} repo(s) ended early at the shared bucket "
            f"({', '.join(sorted(pacer_hits))}); "
            "the rest carries to the next pass",
            file=err,
        )
    failed_repos = frozenset(sync_failed or ())
    budget_skipped_repos = frozenset(budget_skipped)
    try:
        drift_remaining = len(store.drift_flags())
    except (board.StoreError, sqlite3.Error):
        drift_remaining = 0
    try:
        missing = store.missing_for()
    except (board.StoreError, sqlite3.Error):
        missing = []
    if driven:
        # Name the stall of a repo this pass drove: the store-wide
        # oldest row may belong to an undriven repo whose small number
        # would otherwise stand in for this pass's own stall.
        union = _driven_union(driven)
        missing = [row for row in missing if row[0] in union]
    oldest = f"{missing[0][0]}#{missing[0][1]}" if missing else None
    board_kept = boardsweep.board_line(
        len(sync_adopted), len(sync_written), drift_remaining, oldest=oldest
    )
    if board_kept is not None:
        print(f"korapy drive: {board_kept}", file=err)
    if hub is not None:
        if not getattr(hub, "host_id", ""):
            print("korapy drive: hub host id is empty: register this host first", file=err)
            return finish(USAGE)
        try:
            hub.reconcile(store, stop_unit=stop_unit, out=out, err=err, now=now)
        except HubGone as gone:
            print(f"korapy drive: hub unreachable, new claims skipped ({gone})", file=err)
        except HubConfigError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        if hub_epoch_of is None:
            hub_epoch_of = hub.epoch_of
    ctx, fatal = _read_inputs(
        store,
        out,
        err,
        now=now,
        projects_fn=projects_fn,
        live=live,
        limits=limits,
        quotas=quotas,
        ledger=ledger,
        read_labels=read_labels,
        hold_label=hold_label,
        pool=pool,
        repo_map=repo_map,
    )
    if fatal is not None:
        return finish(fatal)
    (
        _items,
        registered,
        live_set,
        limits,
        hold_label,
        read_labels,
        ledger_data,
        quota_for,
        pool,
    ) = ctx
    day_today = None
    day_used = 0
    start_budget = None
    day_units = None
    day_cap = None
    if day_path is not None and max_starts is not None:
        try:
            day_cap = drivestate.resolve_max_starts(max_starts)
        except ValueError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        if day_cap is None:
            day_today = None
        else:
            day_today = drivestate._day_string(now)
            try:
                day_used = read_day_count(day_path, day_today)
            except JournalError as problem:
                print(f"korapy drive: {problem}", file=err)
                return finish(USAGE)
            day_units = _DayUnits(day_path, day_today, day_used, err)
            start_budget = day_cap - day_used
    skip_orphans = False
    production_units = gone_s is None
    if production_units:
        try:
            present_agents, live_units, gone_s = production_orphan_inputs(
                registered, now=now, mapping=repo_map
            )
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        except units.Unreachable as problem:
            print(
                f"korapy drive: cannot read live units, orphan recovery skipped ({problem})",
                file=err,
            )
            skip_orphans = True
    else:
        present_agents = frozenset(present_agents or ())
        live_units = frozenset(live_units or ())
    if held_worktrees is None:
        held_worktrees = {}
        if production_units and not skip_orphans:
            try:
                held_worktrees = foreign_worktree_holders(registered, driven, live_units)
            except units.Unreachable as problem:
                print(
                    "korapy drive: cannot read worktree holders, "
                    f"held worktrees gate as fresh starts ({problem})",
                    file=err,
                )
    authors = _capture_finished_holders(
        store,
        agent_states=agent_states,
        agent_tickets=agent_tickets,
        err=err,
        sync_failed_repos=failed_repos,
        budget_skipped_repos=budget_skipped_repos,
    )
    finished = resolve_finished(
        finished_for, authors, agent_states=agent_states, agent_tickets=agent_tickets
    )
    if worker_resumes is None and worker_resume_state_path is not None:
        worker_resumes = prune_worker_resumes(
            load_worker_resumes(worker_resume_state_path), finished
        )
    freed: dict = {}
    if agent_states is not None:
        try:
            freed = release_reviewed(
                store,
                claims=reviewed_claims(authors, finished),
                live_units=live_units,
                now=now,
                out=out,
                events=journal,
                sync_failed_repos=failed_repos,
                budget_skipped_repos=budget_skipped_repos,
            )
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: finished reconciliation skipped ({problem})", file=err)
        try:
            _items = store.items()
        except board.StoreError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        except sqlite3.Error as problem:
            print(f"korapy drive: cannot read the store: {problem}", file=err)
            return finish(USAGE)
    if not skip_orphans:
        try:
            released = release_orphans(
                store,
                now=now,
                gone_s=gone_s,
                present_agents=present_agents,
                live_units=live_units,
                out=out,
                events=journal,
                agent_states=agent_states,
                agent_tickets=agent_tickets,
                finished=finished,
                sync_failed_repos=failed_repos,
                budget_skipped_repos=budget_skipped_repos,
            )
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: orphan recovery skipped ({problem})", file=err)
        try:
            _items = store.items()
        except board.StoreError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        except sqlite3.Error as problem:
            print(f"korapy drive: cannot read the store: {problem}", file=err)
            return finish(USAGE)
    _maybe_reclaim(
        registered,
        now=now,
        finished=bool(freed) or released > 0,
        err=err,
        journal=journal,
        make_remove=reclaim_make_remove,
        remove_image=reclaim_remove_image,
        scan=reclaim_scan,
        list_images=reclaim_list_images,
        list_containers=reclaim_list_containers,
        resolve_tags=reclaim_resolve_tags,
        entries_fn=reclaim_entries_fn,
        live_fn=reclaim_live_fn,
        list_worktrees=reclaim_list_worktrees,
        worktrees_setting=reclaim_worktrees_setting,
        max_paths=reclaim_max_paths,
        every_s=reclaim_every_s,
        state_path=reclaim_state_path,
        gc_plan=reclaim_gc_plan,
        pr_index_fn=reclaim_pr_index_fn,
        git_run=reclaim_git_run,
    )
    if agent_states is not None and comments_for is not None and tracker_factory is not None:
        comment_errors: dict = {}
        units_now = set(live_units or ())
        holders = {
            key: (_finished_agent(entry), _finished_role(entry))
            for key, entry in (finished or {}).items()
        }
        research_keys = set()
        for item in _items:
            key = (item.repo, item.number)
            if item.state != "open" or key in units_now:
                continue
            if iface.RESEARCH not in (item.labels or ()):
                continue
            if iface.RESEARCHED in (item.labels or ()):
                continue
            if not item.agent or not is_managed_agent(item.agent):
                continue
            agent, role = holders.get(key, (None, None))
            if role != "research" or agent != item.agent:
                continue
            research_keys.add(key)
        try:
            comments_by_key = research_comments_map(
                research_keys, comments_for, errors=comment_errors
            )
        except iface.TrackerRateLimited as problem:
            print(f"korapy drive: research comments rate limited ({problem}), pass stops", file=err)
            return finish(UNREACHABLE)
        for key in sorted(comment_errors):
            print(
                f"{key[0]}#{key[1]}: research comments unreadable,"
                f" claim kept ({comment_errors[key]})",
                file=out,
            )
        try:
            settled = settle_research(
                store,
                tracker_factory,
                research.settlements(
                    _items,
                    holders,
                    comments_by_key,
                    projects={key: driving_project(driven, key[0]) for key in research_keys},
                ),
                live_units=live_units,
                now=now,
                out=out,
                events=journal,
                record_event=record_event,
            )
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: research settlement skipped ({problem})", file=err)
        else:
            freed.update(settled)
            try:
                _items = store.items()
            except board.StoreError as problem:
                print(f"korapy drive: {problem}", file=err)
                return finish(USAGE)
            except sqlite3.Error as problem:
                print(f"korapy drive: cannot read the store: {problem}", file=err)
                return finish(USAGE)
    if comments_for is not None and tracker_factory is not None:
        try:
            _answer_outcome = _run_answer_settlement(
                _items,
                driven=driven,
                live_units=live_units,
                comments_for=comments_for,
                tracker_factory=tracker_factory,
                launcher=launcher,
                now=now,
                finished=finished,
                worker_resumes=worker_resumes,
                worker_resume_max=worker_resume_max,
                worker_resume_backoff_s=worker_resume_backoff_s,
                worker_resume_state_path=worker_resume_state_path,
                answered_max_age_s=answered_max_age_s,
                labels_tracker_factory=labels_tracker_factory,
                out=out,
                err=err,
                events=journal,
                refused_resumes=refused_resumes,
                refused_backoff_max_s=refused_backoff_max_s,
                refused_state_path=refused_state_path,
            )
        except iface.TrackerRateLimited as problem:
            print(f"korapy drive: answer comments rate limited ({problem}), pass stops", file=err)
            return finish(UNREACHABLE)
        if isinstance(_answer_outcome, dict):
            if "worker_resumes" in _answer_outcome:
                worker_resumes = _answer_outcome["worker_resumes"]
            if "refused_resumes" in _answer_outcome:
                refused_resumes = _answer_outcome["refused_resumes"]
            # A close the tracker just took is not in the store yet, and a
            # resume just launched is not in the unit listing yet: without
            # the same-pass adjustment the gate below would still refuse
            # the freed area, or start a second worker in the resumed lane.
            closed_now = set(_answer_outcome.get("closed", ()))
            resumed_now = set(_answer_outcome.get("resumed", ()))
            if closed_now:
                _items = [item for item in _items if (item.repo, item.number) not in closed_now]
            if resumed_now:
                live_units = set(live_units or ()) | resumed_now
                for repo, number in resumed_now:
                    project = driving_project(driven, repo)
                    if project:
                        live_set.add((project, repo, number))
    if review_reader is not None:
        union = _driven_union(driven)
        reviews = review_records_for(
            [item for item in _items if item.repo in union],
            read=review_reader,
            err=err,
        )
    else:
        reviews = None
    try:
        claims_by_key = claim_starts(store, _items)
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy drive: cannot read claims: {problem}", file=err)
        return finish(USAGE)
    try:
        review_by_key = board_review_keys(store, _items)
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy drive: cannot read Status records: {problem}", file=err)
        return finish(USAGE)
    area_configs, area_errors = area_configs_for(registered)
    branch_calls = 0
    if branch_green is None and forge is not None:
        branch_green, branch_calls = branch_green_map(
            _branch_green_repos(_items, _driven_union(driven)),
            forge,
            cache=branch_green_cache,
        )
        unknown_branches = branch_unknown_repos(branch_green)
        for unknown in unknown_branches:
            print(f"korapy drive: {unknown}: no signal on the default branch", file=err)
        running_branches = branch_running_repos(branch_green)
        for running in running_branches:
            print(f"korapy drive: {running}: default branch checks still running", file=err)
        if journal is not None:
            journal.append({"event": "branch_unknown", "repos": unknown_branches, "at": now})
            journal.append({"event": "branch_running", "repos": running_branches, "at": now})
            journal.append(
                {
                    "event": "branch_readings",
                    "readings": branch_readings(branch_green),
                    "at": now,
                }
            )
    hold_labels, hold_disagreements = hold_labels_for(registered)
    gated_rows, problems, eligible_keys, pulls_calls, pulls_limited, pulls_by_key, pull_errors = (
        _gate_all(
            _items,
            registered,
            out,
            now=now,
            live_set=live_set,
            limits=limits,
            quota_for=quota_for,
            pool=pool,
            ledger_data=ledger_data,
            read_labels=read_labels,
            hold_label=hold_label,
            hold_labels=hold_labels,
            hold_disagreements=hold_disagreements,
            released=freed,
            finished=finished,
            agent_roles=agent_roles,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            reviews=reviews,
            index_for=index_for,
            pulls_max_calls=pulls_max_calls,
            claims_by_key=claims_by_key,
            review_by_key=review_by_key,
            driven=driven,
            area_configs=area_configs,
            area_errors=area_errors,
            branch_green=branch_green,
            held_worktrees=held_worktrees,
            load_per_cpu=load_per_cpu,
            max_load_factor=max_load_factor,
            unknown_passes=unknown_passes,
            max_unknown_passes=max_unknown_passes,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            sync_failed_repos=failed_repos,
            budget_skipped_repos=budget_skipped_repos,
            operators=operators,
        )
    )
    log_missing_reviews(out, finished, reviews, _released_rows(_items, freed), driven=driven)
    if reprompt_resume is not None:
        missing = missing_review_records(
            finished, reviews, _released_rows(_items, freed), driven=driven
        )
        # A same-pass release keeps the claim ID in `finished`. The role and
        # outcome carry over only after resolve_finished matches the registry
        # entry. Reprompt needs that entry's unit name to prove session ownership.
        finished_units = finished_for or {}
        reprompt_missing_reviews(
            [
                (repo, number, _finished_agent(finished_units.get((repo, number))) or reviewer)
                for repo, number, reviewer in missing
            ],
            finished=finished,
            reviews=reviews,
            titles={(item.repo, item.number): item.title for item in _items},
            resolve=(
                reprompt_resolve
                if reprompt_resolve is not None
                else _reprompt_target(registered, driven, stuck_project)
            ),
            sessions_root=reprompt_sessions_root,
            run=reprompt_run,
            resume=reprompt_resume,
            out=out,
        )
    if host is None:
        try:
            configured = settings.load(root=None)["drive.agent_host"]
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        host = agent_host_segment(configured, hostname=socket.gethostname())
    if stale_after is None and tracker_factory is not None:
        try:
            stale_after = settings.load(root=None)["board.item_max_age_s"]
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
    area_base = _released_rows(
        _items,
        freed,
        pulls_by_key=pulls_by_key,
        pulls_errors=pull_errors,
        claims_by_key=claims_by_key,
    )
    area_driven = driven if driven is not None else {}
    area_rows: dict = {}
    for project in registered:
        allowed = set(area_driven.get(project.name, ()))
        for (repo, number), area_row in area_base.items():
            if repo in allowed:
                area_rows[(project.name, repo, number)] = area_row
    idle = idle_projects(gated_rows, [project.name for project in registered])
    try:
        final_rows, started, blocked, launched = _claim_and_launch(
            store,
            gated_rows,
            tracker_factory=tracker_factory,
            operators=operators,
            launcher=launcher,
            host=host,
            now=now,
            stale_after=stale_after,
            start_budget=start_budget,
            day_cap=day_cap,
            released=authors,
            finished=finished,
            agent_states=agent_states,
            agent_tickets=agent_tickets,
            live_units=live_units,
            restarts_path=restarts_path,
            agent_roles=agent_roles,
            out=out,
            err=err,
            events=journal,
            day_units=day_units,
            hub=hub,
            driven=driven,
            area_rows=area_rows,
            area_configs=area_configs,
            area_errors=area_errors,
            milestone_projects={name for name, on in milestone_first_for(registered).items() if on},
            idle=idle,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            worker_resume_state_path=worker_resume_state_path,
            push_notices=push_notices,
            push_notice_state_path=push_notice_state_path,
            resume_worktree_of=resume_worktree_of,
            resume_git_run=resume_git_run,
            review_tip_of=review_tip_of,
            refused_resumes=refused_resumes,
            refused_backoff_max_s=refused_backoff_max_s,
            refused_state_path=refused_state_path,
        )
    except HubConfigError as problem:
        print(f"korapy drive: {problem}", file=err)
        return finish(USAGE)
    except ForeignRepoError as problem:
        print(f"korapy drive: {problem}", file=err)
        return finish(USAGE)
    if agent_states is not None:
        defaults = registry.default_config()
        stale = stale_s if stale_s is not None else defaults["stale_s"]
        gone = gone_s if gone_s is not None else defaults["gone_s"]
        launch = restarter if restarter is not None else launcher
        try:
            stuck_restarted, _ = handle_stuck(
                store,
                agent_states=agent_states,
                stale_s=stale,
                gone_s=gone,
                live_units=live_units,
                now=now,
                host=host,
                stuck_project=stuck_project,
                stop_unit=stop_unit,
                restarter=launch,
                tracker_factory=tracker_factory,
                restarts_path=restarts_path,
                out=out,
                err=err,
                events=journal,
                hub_epoch_of=hub_epoch_of,
                read_labels=read_labels,
                hold_label=hold_label,
                hold_labels=hold_labels,
                hold_disagreements=hold_disagreements,
                requested=eligible_keys,
                agent_tickets=agent_tickets,
                driven=driven,
                sync_failed_repos=failed_repos,
                budget_skipped_repos=budget_skipped_repos,
            )
            started += stuck_restarted
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: stuck handling skipped ({problem})", file=err)
        try:
            claimed_max_age_s = boardsweep.claimed_max_age_limit()
        except settings.SettingsError as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE)
        try:
            release_stale_claims(
                store,
                items=_items,
                live_units=live_units,
                agent_states=agent_states,
                agent_tickets=agent_tickets,
                pulls_by_key=pulls_by_key,
                hold_label=hold_label,
                hold_labels=hold_labels,
                hold_disagreements=hold_disagreements,
                stuck_project=stuck_project,
                driven=driven,
                finished=finished,
                agent_roles=agent_roles,
                tracker_factory=tracker_factory,
                now=now,
                max_age_s=claimed_max_age_s,
                out=out,
                events=journal,
                sync_failed_repos=failed_repos,
                budget_skipped_repos=budget_skipped_repos,
            )
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: stale-claim recovery skipped ({problem})", file=err)
    # Bound on every path: the cap note below reads `total` even when day
    # tracking is off (its attention reads None then, the cap being off).
    total = day_units.total if day_units is not None else day_used + started
    if day_today is not None and day_path is not None:
        try:
            write_day_count(day_path, day_today, total)
        except OSError as problem:
            print(f"korapy drive: cannot write the day counter: {problem}", file=err)
    # Starts and skips already hit the journal as the claim path decided
    # them, so a later crash keeps them; only the pass-level cap note
    # lands here. A capped pass names the setting, the count and the
    # UTC-midnight reset in one summary line, so the block is visible
    # without digging through per-candidate journal lines.
    capped = any(row.code == DAY_CAP_CODE for row in final_rows)
    if capped:
        note({"event": "cap", "at": now, "max": max_starts})
        held = sum(1 for row in final_rows if row.code == DAY_CAP_CODE)
        attention = drivestate.day_cap_attention(used=total, cap=day_cap, held=held)
        if attention is not None:
            print(f"korapy drive: {attention['detail']}", file=err)
    run_backfill(
        config=backfill_config,
        items=_items,
        gated=final_rows,
        live_set=live_set,
        limits=limits,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        branch_green=branch_green,
        area_configs=area_configs,
        area_errors=area_errors,
        tracker_factory=tracker_factory,
        backfill_path=(
            backfill_day_path if backfill_day_path is not None else drivestate.backfill_day_path()
        ),
        today=(
            backfill_today
            if backfill_today is not None
            else (day_today if day_today is not None else drivestate._day_string(now))
        ),
        now=now,
        out=out,
        err=err,
        note=note,
    )
    run_triage_release(
        config=triage_release_config,
        items=_items,
        live_set=live_set,
        limits=limits,
        driven=driven,
        hold_label=hold_label,
        hold_labels=hold_labels,
        pulls_by_key=pulls_by_key,
        index_for=index_for,
        pulls_max_calls=pulls_max_calls,
        pulls_calls=pulls_calls,
        claims_by_key=claims_by_key,
        tracker_factory=tracker_factory,
        triage_path=(
            triage_release_day_path
            if triage_release_day_path is not None
            else drivestate.triage_release_day_path()
        ),
        today=(
            triage_release_today
            if triage_release_today is not None
            else (day_today if day_today is not None else drivestate._day_string(now))
        ),
        now=now,
        out=out,
        err=err,
        note=note,
    )
    skipped = drivestate.skipped_by_reason(journal if journal is not None else [])
    if starve_log is not None or starve_state is not None:
        try:
            _record_starvation(
                log_path=starve_log,
                state_path=starve_state,
                rows=((row.verdict, row.code, row.reason) for row in final_rows),
                started=started,
                live=len(live_set),
                cap=limits.total if limits is not None else None,
                rest_budget=(
                    rest_budget
                    if rest_budget is not None or project_budgets is None
                    else _summed_budget(project_budgets)
                ),
                now=now,
                passes=starve_passes,
                renotify_s=starve_renotify_s,
                send=starve_send,
                err=err,
            )
        except (OSError, ValueError, starve.StarveError) as problem:
            print(f"korapy drive: cannot record starvation: {problem}", file=err)
    if tracker_factory is not None:
        try:
            queued_repos = sorted({row.repo for row in store.queued_writes()})
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE, started=started, skipped=skipped)
        pairs = []
        for repo in queued_repos:
            try:
                pairs.append((repo, tracker_factory(repo)))
            except KeyError:
                print(f"korapy drive: {repo}: no tracker for this repo, skipped", file=err)
                continue
        try:
            outcome = mirror.push_repos(store, pairs, operators=operators, now=now)
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: {problem}", file=err)
            return finish(USAGE, started=started, skipped=skipped)
        for line in outcome.errors:
            print(f"korapy drive: {line}", file=err)
    if merge_run is not None:
        projects_for = {}
        for gated in final_rows:
            projects_for.setdefault((gated.repo, gated.number), gated.project)
        rows_by_key = _released_rows(
            _items,
            freed,
            pulls_by_key=pulls_by_key,
            pulls_errors=pull_errors,
            claims_by_key=claims_by_key,
        )
        candidate = merge_candidate(rows_by_key, projects_for, reviews or {})
        if candidate is not None:
            auto = _auto_merge_projects(registered, merge_auto, err)
            if auto.get(candidate.project, False):
                green = (
                    (branch_green or {}).get(candidate.forge_repo, None)
                    if branch_green is not None
                    else None
                )
                if (
                    branch_green is not None
                    and green is not True
                    and green != BRANCH_UNKNOWN
                    and green != BRANCH_RUNNING
                ):
                    if green is False:
                        print(
                            f"korapy drive: not merged {candidate.forge_repo}#{candidate.pr_number} "
                            f"for {candidate.ticket_repo}#{candidate.number}: "
                            "default branch is red, auto-merge paused",
                            file=err,
                        )
                    else:
                        print(
                            f"korapy drive: not merged {candidate.forge_repo}#{candidate.pr_number} "
                            f"for {candidate.ticket_repo}#{candidate.number}: "
                            "default branch status unreadable, auto-merge paused",
                            file=err,
                        )
                else:
                    _attempt_auto_merge(merge_run, candidate, err)
    if no_checks_grace_s is not None and forge is not None and launcher is not None:
        no_checks_projects = {}
        for gated in final_rows:
            no_checks_projects.setdefault((gated.repo, gated.number), gated.project)
        no_checks_rows = _released_rows(
            _items,
            freed,
            pulls_by_key=pulls_by_key,
            pulls_errors=pull_errors,
            claims_by_key=claims_by_key,
        )
        # The repair shares the pass's pulls budget: what the listing
        # already spent leaves this many reads, resolved through the
        # `_pulls_budget` helper, so the repair never spends outside
        # the rendered pulls accounting.
        no_checks_budget = max(0, sync._pulls_budget(pulls_max_calls) - pulls_calls)
        no_checks_outcome = run_no_checks_repair(
            rows_by_key=no_checks_rows,
            projects_for=no_checks_projects,
            live_units=live_units,
            forge=forge,
            launcher=launcher,
            now=now,
            grace_s=no_checks_grace_s,
            forge_max_calls=no_checks_budget,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            worker_resume_state_path=worker_resume_state_path,
            finished=finished,
            skip_keys={(repo, number) for (_, repo, number) in launched},
            out=out,
            err=err,
            events=journal,
            idle=idle,
            refused_resumes=refused_resumes,
            refused_backoff_max_s=refused_backoff_max_s,
            refused_state_path=refused_state_path,
        )
        started += len(no_checks_outcome["resumed"])
        pulls_calls += no_checks_outcome["forge_calls"]
        if no_checks_outcome["forge_limited"]:
            pulls_limited = True
            print(
                f"korapy drive: no-checks repair limited at "
                f"{no_checks_budget} call(s), some tickets left unchecked",
                file=err,
            )
    if forge is not None and index_for is not None:
        # The gate listing only covers tickets the gate could still
        # decide, which excludes the needs-decision label every stuck
        # move applies: without this supplement the sweep below would
        # find no pulls for a labeled stuck row and stay silent. List
        # the missing stuck keys through the same one-listing-per-repo
        # map inside what is left of the pulls budget, so the release
        # actually visits them.
        try:
            stuck_keys = store.pipeline_stuck_rows()
        except (board.StoreError, sqlite3.Error) as problem:
            print(f"korapy drive: stuck listing skipped ({problem})", file=err)
            stuck_keys = []
        else:
            driven_union = _driven_union(driven)
            stuck_missing = sorted(
                key
                for key in stuck_keys
                if key[0] in driven_union
                and key[0] not in failed_repos
                and (pulls_by_key is None or pulls_by_key.get(key) is None)
            )
            if stuck_missing:
                listing_budget = max(0, sync._pulls_budget(pulls_max_calls) - pulls_calls)
                if listing_budget <= 0:
                    pulls_limited = True
                    print(
                        f"korapy drive: stuck listing limited at "
                        f"{listing_budget} call(s), some tickets left unchecked",
                        file=err,
                    )
                else:
                    if pulls_by_key is None:
                        pulls_by_key = {}
                    stuck_found, stuck_used, stuck_capped = linked_pulls_map(
                        stuck_missing,
                        index_for,
                        max_calls=listing_budget,
                        errors=pull_errors,
                        claims_by_key=claims_by_key,
                        now=now,
                    )
                    pulls_by_key.update(stuck_found)
                    pulls_calls += stuck_used
                    if stuck_capped:
                        pulls_limited = True
                        print(
                            f"korapy drive: stuck listing limited at "
                            f"{listing_budget} call(s), some tickets left unchecked",
                            file=err,
                        )
    if forge is not None and pulls_by_key is not None:
        # The stuck release shares the pass's pulls budget: what the
        # listing, the supplement and the repair already spent leaves
        # this many single-PR reads, resolved through the
        # `_pulls_budget` helper, so the sweep never spends outside
        # the rendered pulls accounting.
        stuck_budget = max(0, sync._pulls_budget(pulls_max_calls) - pulls_calls)
        stuck_outcome = stuck_pipeline_sweep(
            store,
            pulls_by_key,
            pr_for=lambda repo, pr_number, _forge=forge: _forge.pull_request(repo, pr_number),
            max_calls=stuck_budget,
            now=now,
            out=out,
            err=err,
            events=journal,
        )
        pulls_calls += stuck_outcome["calls"]
        if stuck_outcome["limited"]:
            pulls_limited = True
            print(
                f"korapy drive: stuck release limited at "
                f"{stuck_budget} call(s), some tickets left unchecked",
                file=err,
            )
    if forge is not None and launcher is not None:
        clean_projects = {}
        for gated in final_rows:
            clean_projects.setdefault((gated.repo, gated.number), gated.project)
        clean_rows = _released_rows(
            _items,
            freed,
            pulls_by_key=pulls_by_key,
            pulls_errors=pull_errors,
            claims_by_key=claims_by_key,
        )
        for key in clean_rows:
            if key not in clean_projects:
                owner = driving_project(driven, key[0])
                if owner:
                    clean_projects[key] = owner
        clean_budget = max(0, sync._pulls_budget(pulls_max_calls) - pulls_calls)
        clean_outcome = run_clean_pr_reviews(
            rows_by_key=clean_rows,
            projects_for=clean_projects,
            operators=operators,
            forge=forge,
            launcher=launcher,
            reviews=reviews,
            finished=finished,
            store=store,
            host=host,
            now=now,
            out=out,
            err=err,
            events=journal,
            idle=idle,
            skip_keys=review_attempts(final_rows, launched),
            forge_max_calls=clean_budget,
            read_labels=read_labels,
            hold_label=hold_label,
            hold_labels=hold_labels,
            hold_disagreements=hold_disagreements,
            quota_for=quota_for,
            ledger=ledger_data,
            held_worktrees=held_worktrees,
        )
        started += len(clean_outcome["started"])
        blocked = blocked or clean_outcome.get("blocked", False)
        pulls_calls += clean_outcome["forge_calls"]
        if clean_outcome["limited"]:
            pulls_limited = True
            print(
                f"korapy drive: clean review limited at "
                f"{clean_budget} call(s), some tickets left unchecked",
                file=err,
            )
    table = [
        Candidate(
            project=gated.project,
            repo=gated.repo,
            number=gated.number,
            kind=gated.kind,
            verdict=gated.verdict,
            reason=gated.reason,
        )
        for gated in final_rows
    ]
    out.write(
        render(
            table,
            label="pass",
            plan=False,
            pulls_calls=pulls_calls,
            pulls_limited=pulls_limited,
            branch_calls=branch_calls,
            branch_green=branch_green,
        )
    )
    for problem in problems:
        print(problem, file=err)
    if problems:
        return finish(USAGE, started=started, skipped=skipped)
    if sync_store_errors and seen == 0:
        return finish(USAGE, started=started, skipped=skipped)
    if sync_errors and seen == 0:
        return finish(UNREACHABLE, started=started, skipped=skipped)
    if hub is not None and hub.down:
        return finish(UNREACHABLE, started=started, skipped=skipped)
    if blocked and started == 0:
        return finish(UNREACHABLE, started=started, skipped=skipped)
    if sync_refused and seen == 0:
        return finish(NO, started=started, skipped=skipped)
    if capped:
        return finish(NO, started=started, skipped=skipped)
    if seen == 0 and _pass_budget_spent(rest_budget, project_budgets):
        return finish(NO, started=started, skipped=skipped)
    return finish(OK, started=started, skipped=skipped)


def run_pass(
    *,
    plan,
    store,
    lock_path,
    out,
    err,
    now=None,
    projects_fn=None,
    live=None,
    limits=None,
    quotas=None,
    ledger=None,
    read_labels=None,
    hold_label=None,
    pool=None,
    tracker_factory=None,
    operators=None,
    launcher=None,
    host=None,
    stale_after=None,
    present_agents=None,
    live_units=None,
    gone_s=None,
    agent_states=None,
    stale_s=None,
    stop_unit=None,
    restarter=None,
    restarts_path=None,
    stuck_project=None,
    agent_roles=None,
    agent_tickets=None,
    finished_for=None,
    journal_path=None,
    pause_path=None,
    hard_pause_path=None,
    freeze_path=None,
    day_path=None,
    max_starts=None,
    hub_epoch_of=None,
    hub=None,
    repo_map=None,
    review_reader=None,
    index_for=None,
    pulls_max_calls=None,
    rest_budget=None,
    driven,
    quota_refresh_after_s=None,
    quota_load_reader=None,
    merge_run=None,
    merge_auto=None,
    reprompt_resume=None,
    reprompt_run=None,
    reprompt_resolve=None,
    reprompt_sessions_root=None,
    comments_for=None,
    record_event=None,
    clock=None,
    branch_green=None,
    forge=None,
    branch_green_cache=None,
    as_json=False,
    held_worktrees=None,
    reclaim_make_remove=None,
    reclaim_remove_image=None,
    reclaim_scan=None,
    reclaim_list_images=None,
    reclaim_list_containers=None,
    reclaim_resolve_tags=None,
    reclaim_entries_fn=None,
    reclaim_live_fn=None,
    reclaim_list_worktrees=None,
    reclaim_worktrees_setting=None,
    reclaim_max_paths=None,
    reclaim_every_s=None,
    reclaim_state_path=None,
    reclaim_gc_plan=None,
    reclaim_pr_index_fn=None,
    reclaim_git_run=None,
    load_per_cpu=None,
    max_load_factor=None,
    max_unknown_passes=None,
    unknown_streak_path=None,
    starve_log=None,
    starve_state=None,
    starve_send=None,
    starve_passes=None,
    starve_renotify_s=None,
    dashboard_api_addr=None,
    dashboard_api_installed=None,
    dashboard_api_probe=None,
    dashboard_api_state_path=None,
    dashboard_api_alert_after_s=None,
    dashboard_api_send=None,
    project_order=None,
    project_budgets=None,
    read_starvation_path=None,
    pacer_starvation_path=None,
    backfill_config=None,
    backfill_day_path=None,
    backfill_today=None,
    triage_release_config=None,
    triage_release_day_path=None,
    triage_release_today=None,
    worker_resumes=None,
    worker_resume_max=None,
    worker_resume_backoff_s=None,
    worker_resume_state_path=None,
    answered_max_age_s=None,
    labels_tracker_factory=None,
    push_notices=None,
    push_notice_state_path=None,
    resume_worktree_of=None,
    resume_git_run=None,
    review_tip_of=None,
    no_checks_grace_s=None,
    refused_resumes=None,
    refused_backoff_max_s=None,
    refused_state_path=None,
) -> int:
    """One pass: gate and print, or sync, claim, launch, merge, mirror and print.

    `--plan` holds no lock and writes nothing: no sync, orphan or
    finished release, hub contact, claim, mirror, launch, restart,
    give-up, journal or day-counter write, whatever seams are passed.
    The non-plan pass takes
    the drive lock, releases reviewed claims, releases
    provably-dead claims, and claims through the store transaction, then
    launches through `launcher` (the existing launch path in production;
    with no launcher the pass stops after claiming and records that),
    handles stuck claims, and drains the mirror backlog through the
    per-repo trackers. `tracker_factory` maps a tracker repo to its
    tracker (labels or board, built by the one factory); with none
    there is no sync, no freshness re-read, no mirror and no give-up
    post. `operators` maps tracker repos to operator logins for the sync
    and mirror steps; `host` is the agent-id host segment on its claims
    (None resolves `drive.agent_host` once, hashing the hostname when
    empty, so the raw hostname never reaches the tracker); `stale_after`
    bounds the cached rows a claim may use without a live re-read.
    `present_agents` (ids with a live or stale registry entry),
    `live_units` ((repo, number) pairs with a live unit) and `gone_s`
    feed orphan recovery; `gone_s=None` reads all three from the host
    instead. The plan pass filters its finished-reviewer simulation
    by `live_units` exactly like the claiming pass filters its
    release; the production CLI supplies the host units. The stuck
    sweep runs only when `agent_states` (ids to
    (state, last_seen)) is given: `stale_s` bounds its heartbeats,
    `stop_unit(repo, number)` stops a ticket, the restarter (or
    `launcher` when None) relaunches it, `restarts_path` persists the
    budget (in memory when None), and `stuck_project(repo, number)`
    names the owning project. With no stop or launch seam a stuck row is
    left held; a failed seam keeps the claim. `hub_epoch_of` maps
    (repo, number) to the hub row's fencing epoch for the stuck epoch
    check (None means single-host: no check); an explicit seam wins
    over the hub table the pass builds. `hub` is the injected hub
    facade for the claim path and the reconnect (None means
    single-host: zero hub calls). `finished_for`
    ({(repo, number): (agent id, role, outcome)} for the newest finished
    entry per ticket) feeds the reviewer and fix-round readiness
    alongside the same-pass capture, and the missing-record check.
    `worker_resumes` (the `load_worker_resumes` map, or the
    `worker_resume_state_path` file loaded and pruned against the
    pass's finished entries when no map is threaded) bounds the
    failed-worker resumes the gate diverts from the reviewer
    takeover; `worker_resume_max` and `worker_resume_backoff_s`
    (None reads the host settings) bound the attempts and the wait
    between them. `push_notices` (the `load_push_notices` map, or the
    `push_notice_state_path` file when no map is threaded) remembers
    which tickets already had their free push-notice resume: a
    resume with local commits ahead of the remote branch carries the
    push notice and spends no round the first time, then counts
    normally. A failed-worker resume journals the ticket
    worktree's uncommitted state through `resume_worktree_of`
    ((repo, number, title) to the workdir, None skipping the journal
    detail) and `resume_git_run` (the git runner, None reading the
    host), relaunches the holder's session with the failure note, and
    persists each attempt. `review_tip_of` ((repo, number, title) to
    the (tip, base) shas, None skipping the check) refuses a reviewer
    start while the branch has no pushed commit.
    `agent_roles` ({agent id: role} for visible
    entries) serializes a fix behind a reviewer holder; unknown
    holders proceed as before. `agent_tickets` ({agent id: (repo,
    number)} for visible entries naming a ticket) is the ticket index
    the stuck sweep, the finished-claims scan and the fix-round
    readiness resolve holders through: a claim's holder id never names
    its unit-name entry. The plan pass reads it too, so `--plan`
    prints the same reviewer-holder skips. When `pause_path` names an
    existing pause file, or `freeze_path` a standing freeze, either
    pass reports it and exits 1, starting nothing; when
    `hard_pause_path` names an existing hard pause file, either pass
    reports it and exits 0 without touching the tracker, the freeze,
    the lock or any agent state; the non-plan pass first ends a
    freeze whose until tickets all read merged, through
    `tracker_factory`, and then runs; a pause file the freeze did not
    own still holds the pass. A plan never releases, so a dry
    run changes nothing. When `journal_path` is set, the non-plan pass journals its
    decisions, restarts and give-ups included; when `day_path` and
    `max_starts` are set, fresh starts beyond the day's budget become
    `cap` skips, only `start` and `research` launches count (resumes,
    fixes, reviews and restarts stay exempt, and 0 disables the cap),
    and the pass ends with exit 1 plus one summary line naming the
    held count, the count and the cap. `review_reader`
    feeds the gate's fix-round threshold from the ticket session dirs
    (reads only, like the registry); with none the threshold sees no
    records, exactly as before. Only rows in a repository the pass
    drives are read, so a foreign row never reaches the lookup and
    prints no error line. `index_for` feeds the pass's one linked-pull
    map, which the eligibility rows and the gate rows share; with none
    every row reads empty. `--plan` takes it too when given (deriving
    it from `tracker_factory` when that is given instead), so the
    plan lists pulls read-only and gates on the same open-pull check;
    without either, a dry run lists nothing. `pulls_max_calls` caps
    the listing calls (None reads the `drive.pulls_max_calls` host
    setting); a capped pass prints "pulls lookup limited" and refuses
    the unchecked starts. `rest_budget` (None spends uncapped and
    prints nothing) caps the pass's REST calls through its trackers;
    the pass prints its spend, and a pass past its budget stops its
    loop reads early while the rest carries to the next pass; a pass
    that syncs nothing past its budget exits 1, like the pulls cap.
    `comments_for` reads one finished research
    ticket's comment bodies for the research finish (None settles no
    research row); `record_event` reports each answered finding as
    `(project, repo, number, findings)` for the dashboard attention.
    `quota_refresh_after_s`
    re-reads stale quota at the start of the non-plan pass, before the
    sync, only; `--plan` never takes it, so a dry run runs no reader.
    `quota_load_reader` builds those readers. `merge_run` (None merges
    nothing; it takes the candidate and returns a `MergeOutcome`,
    owning the serialized merge path and its errors) and `merge_auto`
    (None resolves each project's own `merge.auto` setting, a bool
    applies pass-wide, a mapping is a per-project allowlist) feed the
    auto-merge step of the non-plan pass, which attempts at most one
    merge and logs the outcome; `--plan` never takes it, so a
    dry run contacts no forge. `now` defaults to the wall
    `quota_load_reader` builds those readers. `reprompt_resume` is the
    review-record resume seam (`(repo, number, tgt, message) -> unit`,
    None resumes nothing: the `review-missing` skips stand, exactly as
    before); with it the claiming pass resumes each recordless
    reviewer once through `reprompt_missing_reviews`, while `--plan`
    never resumes. `reprompt_run` is the git run seam behind the
    remote tip reads, `reprompt_resolve` the launch-target resolver
    (None resolves over the registered projects), and
    `reprompt_sessions_root` the sessions root holding the resume
    marks (None reads the host default). `now` defaults to the wall
    clock; every other None means the host default, so tests inject
    plain data or fakes at those seams and
    production reads the host. `clock` (None reads the wall clock)
    stamps the claiming pass's `pass_end` and measures its `duration_s`.
    `repo_map` is the pass's one
    per-project short-to-tracker map ({project name: {short [[repo]]
    name: tracker repo}}), built by `production_repo_maps` once per
    production pass; with none, the readers that need it resolve
    their own. `driven` ({project name:
    tracker repos it drives}, through the one `driven_repos`
    resolver; required, and an empty mapping drives nothing) keeps
    candidate selection, the claim path and the stuck sweep on each
    project's own repositories; production always passes it.
    `as_json` prints the plan as the `render_json` document instead of
    the table (plan only; the claiming pass ignores it).
    `reclaim_make_remove` builds the contained remover the hygiene
    reclaim sweep deletes through (required with no default; with none
    the sweep never runs), `reclaim_scan`, `reclaim_entries_fn`,
    `reclaim_live_fn`, `reclaim_list_worktrees` and
    `reclaim_worktrees_setting` are its planning seams (with none the
    sweep never runs; the entries and live readers run only once the
    sweep is due, and unreadable entries skip even a due sweep, since
    an unreadable registry proves nothing), `reclaim_gc_plan`,
    `reclaim_pr_index_fn` and `reclaim_git_run` are its worktree-phase
    seams (with none the sweep skips merged worktrees),
    `reclaim_max_paths` bounds the pass (None reads
    `reclaim.max_paths`; zero disables the sweep),
    `reclaim_every_s` gates the periodic sweep (None reads
    `reclaim.every_s`) and `reclaim_state_path` persists its stamp
    (None keeps no stamp, so only finished tickets trigger a sweep).
    `--plan` never reclaims. `starve_log`
    and `starve_state` enable the starvation watchdog: the claiming
    pass appends one numeric line to the log and folds it into the
    episode state, announcing through `starve_send` (None prints the
    text to the pass's error stream); None disables each write, and a
    plan pass never writes either way. `starve_passes` and
    `starve_renotify_s` tune the verdict and the renotify window (None
    reads the `starvation.*` defaults). `project_order` (None keeps
    the registration order and prints no order line) is the stated
    project sequence the sync and the plan show; `project_budgets`
    (None syncs uncapped exactly as before) is `{project name:
    RestBudget}` slicing the pass's read allowance between projects,
    and the claiming pass prints one line per project starved of its
    share instead of a line per repo; `read_starvation_path` (None
    records nothing and boosts nothing) persists the per-project
    read-starvation record the next pass serves first and the doctor
    reads, judged over `starve_passes` consecutive passes;
    `pacer_starvation_path` (None records nothing) persists the
    machine-wide pacer-starvation record the doctor's
    `pacer-starvation` row reads. `dashboard_api_addr` (None, or None
    `dashboard_api_installed`, records nothing) probes the dashboard
    API once per pass and prints one state line; `dashboard_api_probe`
    (None reads the loopback health route) injects the probe,
    `dashboard_api_state_path` (None keeps no outage state) persists
    the outage beside the other loop state, `dashboard_api_send`
    (None prints to the pass's error stream) carries the alert, and
    `dashboard_api_alert_after_s` (None reads the
    `drive.dashboard_api_alert_after_s` default) bounds the quiet
    outage before the one ALERT line; a plan pass never probes.
    `unknown_streak_path` (None keeps
    no count, so a blind sensor stays fail-open exactly as before)
    persists the consecutive-blind-load count the load gate fails
    closed on: the claiming pass records this pass's reading inside
    the single-instance lock after the pause checks, so a paused or
    lock-contended pass touches no streak state; a plan pass reads
    the file and never writes; `max_unknown_passes` (None reads the
    `admission.max_unknown_passes` default) bounds the blind run the
    gate still starts through. Returns
    the exit code.
    """
    moment = time.time() if now is None else now
    if hard_pause_path is not None:
        try:
            held = pause.hard_holds(hard_pause_path)
        except OSError as problem:
            print(f"korapy drive: cannot read the hard pause file: {problem}", file=err)
            return USAGE
        if held is not None:
            print(f"korapy drive: hard paused: {held}", file=err)
            return OK
    if pause_path is not None:
        try:
            reason = pause_reason(pause_path, freeze_path)
        except (OSError, freeze.FreezeError) as problem:
            print(f"korapy drive: cannot read the pause file: {problem}", file=err)
            return USAGE
        if reason is not None:
            if (
                not plan
                and freeze_path is not None
                and _release_freeze(freeze_path, pause_path, tracker_factory, out)
            ):
                try:
                    reason = pause_reason(pause_path)
                except (OSError, freeze.FreezeError) as problem:
                    print(f"korapy drive: cannot read the pause file: {problem}", file=err)
                    return USAGE
            if reason is not None:
                print(f"korapy drive: paused: {reason}", file=err)
                if not plan and (starve_log is not None or starve_state is not None):
                    try:
                        _record_paused_starvation(
                            log_path=starve_log,
                            state_path=starve_state,
                            reason=reason,
                            now=moment,
                            passes=starve_passes,
                            renotify_s=starve_renotify_s,
                            send=starve_send,
                            err=err,
                        )
                    except (OSError, ValueError, starve.StarveError) as problem:
                        print(f"korapy drive: cannot record starvation: {problem}", file=err)
                return NO
    args = {
        "now": moment,
        "projects_fn": projects_fn,
        "live": live,
        "limits": limits,
        "quotas": quotas,
        "ledger": ledger,
        "read_labels": read_labels,
        "hold_label": hold_label,
        "pool": pool,
    }
    if plan:
        if unknown_streak_path is not None:
            recorded = load_unknown_streak(unknown_streak_path)
        else:
            recorded = 0
        unknown_passes = next_unknown_streak(recorded, load_per_cpu)
        if index_for is None and tracker_factory is not None:
            # The plan reads the same linked-pull map as the claiming
            # pass through the one `pulls_index_for` resolver, so its
            # rows gate on the same open-pull check; without a tracker
            # factory the rows read empty pulls, exactly as before.
            index_for = pulls_index_for(tracker_factory)
        return _pass(
            store,
            out,
            err,
            label="plan",
            agent_states=agent_states,
            finished_for=finished_for,
            agent_roles=agent_roles,
            agent_tickets=agent_tickets,
            live_units=live_units,
            repo_map=repo_map,
            review_reader=review_reader,
            driven=driven,
            branch_green=branch_green,
            forge=forge,
            branch_green_cache=branch_green_cache,
            as_json=as_json,
            held_worktrees=held_worktrees,
            load_per_cpu=load_per_cpu,
            max_load_factor=max_load_factor,
            unknown_passes=unknown_passes,
            max_unknown_passes=max_unknown_passes,
            project_order=project_order,
            read_starvation_path=read_starvation_path,
            worker_resumes=worker_resumes,
            worker_resume_max=worker_resume_max,
            worker_resume_backoff_s=worker_resume_backoff_s,
            backfill_config=backfill_config,
            backfill_day_path=backfill_day_path,
            backfill_today=backfill_today,
            triage_release_config=triage_release_config,
            triage_release_day_path=triage_release_day_path,
            triage_release_today=triage_release_today,
            index_for=index_for,
            pulls_max_calls=pulls_max_calls,
            operators=operators,
            **args,
        )
    try:
        with drive_lock(lock_path):
            if unknown_streak_path is not None:
                recorded = load_unknown_streak(unknown_streak_path)
                unknown_passes = next_unknown_streak(recorded, load_per_cpu)
                try:
                    save_unknown_streak(unknown_streak_path, unknown_passes)
                except OSError as problem:
                    print(
                        f"korapy drive: cannot record the load streak: {problem}",
                        file=err,
                    )
            else:
                unknown_passes = next_unknown_streak(0, load_per_cpu)
            try:
                _record_dashboard_api(
                    addr=dashboard_api_addr,
                    installed=dashboard_api_installed,
                    probe=dashboard_api_probe,
                    state_path=dashboard_api_state_path,
                    alert_after_s=dashboard_api_alert_after_s,
                    send=dashboard_api_send,
                    err=err,
                    now=moment,
                )
            except (OSError, ValueError, dashboardapi.DashboardApiError) as problem:
                print(f"korapy drive: cannot record dashboard api state: {problem}", file=err)
            return _launching_pass(
                store,
                out,
                err,
                tracker_factory=tracker_factory,
                operators=operators,
                launcher=launcher,
                host=host,
                stale_after=stale_after,
                present_agents=present_agents,
                live_units=live_units,
                gone_s=gone_s,
                agent_states=agent_states,
                stale_s=stale_s,
                stop_unit=stop_unit,
                restarter=restarter,
                restarts_path=restarts_path,
                stuck_project=stuck_project,
                agent_roles=agent_roles,
                agent_tickets=agent_tickets,
                finished_for=finished_for,
                journal_path=journal_path,
                day_path=day_path,
                max_starts=max_starts,
                hub_epoch_of=hub_epoch_of,
                hub=hub,
                repo_map=repo_map,
                review_reader=review_reader,
                index_for=index_for,
                pulls_max_calls=pulls_max_calls,
                rest_budget=rest_budget,
                driven=driven,
                quota_refresh_after_s=quota_refresh_after_s,
                quota_load_reader=quota_load_reader,
                merge_run=merge_run,
                merge_auto=merge_auto,
                reprompt_resume=reprompt_resume,
                reprompt_run=reprompt_run,
                reprompt_resolve=reprompt_resolve,
                reprompt_sessions_root=reprompt_sessions_root,
                comments_for=comments_for,
                record_event=record_event,
                clock=clock,
                branch_green=branch_green,
                forge=forge,
                branch_green_cache=branch_green_cache,
                held_worktrees=held_worktrees,
                reclaim_make_remove=reclaim_make_remove,
                reclaim_remove_image=reclaim_remove_image,
                reclaim_scan=reclaim_scan,
                reclaim_list_images=reclaim_list_images,
                reclaim_list_containers=reclaim_list_containers,
                reclaim_resolve_tags=reclaim_resolve_tags,
                reclaim_entries_fn=reclaim_entries_fn,
                reclaim_live_fn=reclaim_live_fn,
                reclaim_list_worktrees=reclaim_list_worktrees,
                reclaim_worktrees_setting=reclaim_worktrees_setting,
                reclaim_max_paths=reclaim_max_paths,
                reclaim_every_s=reclaim_every_s,
                reclaim_state_path=reclaim_state_path,
                reclaim_gc_plan=reclaim_gc_plan,
                reclaim_pr_index_fn=reclaim_pr_index_fn,
                reclaim_git_run=reclaim_git_run,
                load_per_cpu=load_per_cpu,
                max_load_factor=max_load_factor,
                unknown_passes=unknown_passes,
                max_unknown_passes=max_unknown_passes,
                starve_log=starve_log,
                starve_state=starve_state,
                starve_send=starve_send,
                starve_passes=starve_passes,
                starve_renotify_s=starve_renotify_s,
                project_order=project_order,
                project_budgets=project_budgets,
                read_starvation_path=read_starvation_path,
                pacer_starvation_path=pacer_starvation_path,
                backfill_config=backfill_config,
                backfill_day_path=backfill_day_path,
                backfill_today=backfill_today,
                worker_resumes=worker_resumes,
                worker_resume_max=worker_resume_max,
                worker_resume_backoff_s=worker_resume_backoff_s,
                worker_resume_state_path=worker_resume_state_path,
                answered_max_age_s=answered_max_age_s,
                labels_tracker_factory=labels_tracker_factory,
                push_notices=push_notices,
                push_notice_state_path=push_notice_state_path,
                resume_worktree_of=resume_worktree_of,
                resume_git_run=resume_git_run,
                review_tip_of=review_tip_of,
                no_checks_grace_s=no_checks_grace_s,
                refused_resumes=refused_resumes,
                refused_backoff_max_s=refused_backoff_max_s,
                refused_state_path=refused_state_path,
                **args,
            )
    except LockHeld as held:
        print(f"korapy drive: {held}", file=err)
        return RACE
    except LockError as problem:
        print(f"korapy drive: {problem}", file=err)
        return USAGE


def cmd_note_failure(
    args, *, journal_path=None, state_path=None, send=None, now=None, renotify_s=None
) -> int:
    """Record one failed pass through the unit's failure hook.

    Reads the last journal pass end: an exit outside 0 and 1 records a
    failed-pass episode through the same announce path as a starved
    fleet (a stale pass start older than the pass start timeout with no
    newer pass end reads as a death with no exit); 0 or 1 clears a
    failed-pass episode and stays quiet, like any other pass end with
    nothing new. A lock-contended pass (exit 2) writes no pass end, so
    when the hook fires for one while the lock holder still runs (a
    pass start newer than the last end, still inside the start
    timeout), the hook stays quiet without touching the episode
    instead of re-announcing a stale failure end. Returns 0 when an
    episode was recorded, 1 when there was nothing to do, 4 when the
    journal or the notify state cannot be read. `send` (None prints
    the text to stderr) and `now` are the test seams; production
    resolves the journal, the state file and the
    `starvation.renotify` window from the host.
    """
    _ = args
    journal = journal_path if journal_path is not None else drivestate.journal_path()
    state_file = state_path if state_path is not None else drivestate.starve_state_path()
    moment = time.time() if now is None else now
    try:
        end, dangling = starve.last_pass_outcome(journal)
    except OSError as problem:
        print(f"korapy drive: cannot read the journal: {problem}", file=sys.stderr)
        return USAGE
    try:
        state = starve.load_state(state_file)
    except starve.StarveError as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return USAGE
    if renotify_s is None:
        try:
            resolved = settings.load(root=None)
            renotify_s = starve.resolve_renotify_s(resolved["starvation.renotify"])
        except (settings.SettingsError, KeyError, ValueError):
            renotify_s = starve.DEFAULT_RENOTIFY_S
    outcome = None
    if end is not None:
        if end["exit"] not in (0, 1):
            if dangling is not None and moment - dangling <= drivestate.SERVICE_TIMEOUT_START_SEC:
                return NO
            outcome = ("failed", end)
        else:
            outcome = ("quiet", end)
    elif dangling is not None and moment - dangling > drivestate.SERVICE_TIMEOUT_START_SEC:
        outcome = ("died", {"at": dangling, "exit": None})
    if outcome is None:
        return NO
    kind, event = outcome
    if kind == "quiet":
        if isinstance(state, dict) and state.get("kind") == "failed-pass":
            try:
                starve.clear_state(state_file)
            except OSError as problem:
                print(f"korapy drive: cannot clear starvation: {problem}", file=sys.stderr)
                return USAGE
        return NO
    new_state, notify = starve.update_on_failure(
        state, at=event["at"], exit_code=event["exit"], renotify_s=renotify_s
    )
    try:
        starve.save_state(state_file, new_state)
    except OSError as problem:
        print(f"korapy drive: cannot record starvation: {problem}", file=sys.stderr)
        return USAGE
    if notify is not None:
        text, key = notify
        if send is None:
            print(text, file=sys.stderr)
        else:
            send(text, key=key)
    return OK


def cmd_install_timer(args: argparse.Namespace) -> int:
    """Install and enable the user timer: the explicit operator step.

    The only path that writes or enables units. Passes never reach it:
    the `drive` verb calls it only for `install-timer`. The cadence
    comes from the `drive.period` setting, resolved here: a reinstall
    picks up a changed period.
    """
    _ = args
    try:
        period = settings.load(root=None)["drive.period"]
    except settings.SettingsError as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return USAGE
    try:
        service_path, timer_path, changed = install_timer(period=period)
    except units.Unreachable as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return UNREACHABLE
    except TimerError as problem:
        print(f"korapy drive: {problem}", file=sys.stderr)
        return USAGE
    if changed:
        sys.stdout.write(
            f"installed {service_path}\ninstalled {timer_path}\nenabled {TIMER_NAME}\n"
        )
    else:
        sys.stdout.write(
            f"unchanged {service_path}\nunchanged {timer_path}\nenabled {TIMER_NAME}\n"
        )
    return OK
