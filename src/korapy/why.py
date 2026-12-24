"""`korapy why REPO N`: one read-only answer to "why is ticket N stuck?".

Joins the ticket's plan row (the eligibility verdict and skip reason
the dispatch pass would print), its store claim, its live agents, its
newest session and its age, its latest review record, the merge gate
rows and the last journal rows, each from its existing reader. The
plan row gates through the same pulls index as `drive --plan` and
reads the default-branch status through the pass forge, so an open
linked pull or a red default branch shows the same skip reason here;
the claim, agents, session, review and journal read local state, and
the merge rows stay unavailable without a merge read.

Exit codes: 0 the ticket is known to at least one reader, 1 it is
well-formed but no reader knows it, 4 usage (a bad repo or number,
or unreadable local state).
"""

import io
import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Callable

from korapy import (
    backfill,
    board,
    drive,
    freeze,
    needsyou,
    paths,
    prompts,
    registry,
    reviewrecord,
    settings,
)

OK, NO, USAGE = 0, 1, 4

#: Journal rows shown without `--last`.
DEFAULT_LAST = 10

#: What an unavailable merge section reports: no merge read.
MERGE_UNAVAILABLE = (
    "no merge read; why reads the default-branch gate but never "
    "the merge checks (run `korapy merge REPO N --pr P --plan` for the gate rows)"
)


class SetupError(Exception):
    """Local state for `why` could not be read (exit 4)."""


@dataclass(frozen=True)
class Setup:
    """The production handles `cmd_why` reads through, closed afterwards.

    `forge` is the pass forge the plan row gates through (None reads
    nothing, disabling the default-branch check exactly like the
    pass with no forge). `load_per_cpu`/`max_load_factor` are the
    production load readings the plan row gates through, like
    `drive --plan`, so a hot host reports the same load refusal here.
    `unknown_passes` is the consecutive-blind count entering this
    read (0 reads fail-open below the limit); `max_unknown_passes`
    is the blind-pass limit (None reads the default).
    """

    store: object
    registered: list
    pairs: list
    inputs: object = None
    note: object = None
    paused: object = None
    forge: object = None
    load_per_cpu: object = None
    max_load_factor: object = None
    unknown_passes: object = 0
    max_unknown_passes: object = None
    close: Callable[[], None] = lambda: None


def _pairs_of(pairs):
    if hasattr(pairs, "items"):
        return list(pairs.items())
    return [(short, tracker) for short, tracker in (pairs or [])]


def resolve(repo, pairs):
    """`(trackers, local)` for an input repo spelling.

    `trackers` are the store/journal spellings (every tracker repo a
    matching short feeds, or the input itself); `local` is the
    session-dir spelling through the review-record resolver, the one
    place that spelling is decided, so the two never disagree.
    Raises ValueError naming the key when no entry feeds it.
    """
    key = str(repo or "")
    items = _pairs_of(pairs)
    trackers = [tracker for short, tracker in items if short == key]
    if trackers:
        return trackers, key
    return [key], reviewrecord.local_repo(key, items)


def _age(value, now):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0, int(now - value))


def waiting_from_journal(journal, number, now):
    """The transient wait for one ticket from its journal rows, or None. Pure.

    The journal rows are already filtered to the ticket's trackers, so
    rows match on the exact `#N` tail (tracker spellings vary, but a
    row for ticket 12 never matches ticket 2). A waiting event, or a
    skip event with a transient gate or launch refusal (the one
    classifier in `starve`), opens or extends the wait; any other row
    for the ticket (a start, restart, release or give-up) ends it, so
    an old wait cannot outlive the retry that cleared it. Returns
    `{"reason", "age_s"}` from the latest note and the first note's
    clock, with `age_s` None when neither clock reads.
    """
    from korapy import starve

    want = str(number)
    first_at = None
    note = None
    for row in journal or ():
        if not isinstance(row, dict):
            continue
        ticket = row.get("ticket")
        if not isinstance(ticket, str):
            continue
        _head, sep, tail = ticket.rpartition("#")
        if not sep or tail != want:
            continue
        event = row.get("event")
        if event == "waiting" and isinstance(row.get("reason"), str) and row["reason"]:
            current = row["reason"]
        elif event == "skip":
            current = starve.transient_note(row.get("code"), row.get("reason"))
            if current is None:
                note = None
                first_at = None
                continue
        else:
            note = None
            first_at = None
            continue
        at = row.get("at")
        if first_at is None and isinstance(at, (int, float)) and not isinstance(at, bool):
            first_at = float(at)
        note = current
    if note is None:
        return None
    age_s = None
    if first_at is not None and isinstance(now, (int, float)) and not isinstance(now, bool):
        age_s = max(0, int(now - first_at))
    return {"reason": note, "age_s": age_s}


def worker_section(
    agents, worker_resumes, *, spellings, number, holder, resume_max, backoff_s, now
):
    """The worker-failure line data, or None. Pure.

    `agents` are the ticket's agent rows (with outcome); `worker_resumes`
    the resume state; `spellings` the repo spellings the saved keys may
    use; `holder` the current claim holder (or ""). Returns
    `{"outcome", "resumed", "of", "next_in_s"}` for the newest finished
    non-reviewer run that ended failed work, else None. A count recorded
    for another holder reads as no resume yet, like the gate. The worker
    line never marks the ticket known: it explains a wait, like the
    fleet and backfill lines.
    """
    newest = None
    for entry in agents or ():
        if not isinstance(entry, dict):
            continue
        if entry.get("state") != registry.FINISHED:
            continue
        if (entry.get("role") or "") == reviewrecord.REVIEWER_ROLE:
            continue
        if not drive.worker_failed_outcome(entry.get("outcome")):
            continue
        seen = entry.get("last_seen")
        at = seen if isinstance(seen, (int, float)) and not isinstance(seen, bool) else 0
        if newest is None or at > newest[0]:
            newest = (at, entry.get("outcome"))
    if newest is None:
        return None
    _, outcome = newest
    resumed = 0
    next_in_s = None
    for spelling in spellings or ():
        saved = (worker_resumes or {}).get((spelling, number))
        if not isinstance(saved, dict):
            continue
        if holder and saved.get("agent") != holder:
            continue
        seen = saved.get("count")
        if isinstance(seen, int) and not isinstance(seen, bool) and seen >= 1:
            resumed = seen
            stamped = saved.get("at")
            if isinstance(stamped, (int, float)) and not isinstance(stamped, bool):
                wait = float(stamped) + backoff_s - now
                if resumed < resume_max and wait > 0:
                    next_in_s = wait
        break
    return {"outcome": outcome, "resumed": resumed, "of": resume_max, "next_in_s": next_in_s}


def explain(
    repo,
    number,
    *,
    paused=None,
    plan=None,
    claim=None,
    agents=(),
    session=None,
    review=None,
    merge=None,
    journal=(),
    now=0.0,
    fleet=None,
    backfill=None,
    worker=None,
):
    """The ticket's joined document from plain reader data. Pure.

    Each section is what its reader returned (None or empty when it
    knows nothing); ages count back from `now`. `known` is true when
    any reader knows the ticket. `paused` is the pause/freeze reason
    holding the whole pass, or None: it never marks the ticket known,
    but it is often why nothing moves. `fleet` is the starvation
    reading (the active episode, or the loader's error): it never
    marks the ticket known either, but names the fleet state when a
    waiting ticket's reason is idle capacity. `backfill` is the
    backfill line for a held ticket (eligible-and-waiting or the one
    reason it is not, with the numbers): the store holds a row for
    the ticket, so it marks the ticket known. `worker` is the
    worker-failure line data (`worker_section`): the terminal outcome
    of the newest failed worker run plus the resumes spent of the host
    budget and the next try when one waits; it never marks the ticket
    known either.
    """
    agents = [dict(entry, age_s=_age(entry.get("last_seen"), now)) for entry in agents or ()]
    journal = list(journal or ())
    waiting = waiting_from_journal(journal, number, now)
    if claim is not None:
        claim = dict(claim, age_s=_age(claim.get("claimed_at"), now))
    if session is not None:
        session = dict(session, age_s=_age(session.get("mtime"), now))
    doc = {
        "repo": repo,
        "number": number,
        "known": bool(
            plan is not None
            or claim is not None
            or agents
            or session is not None
            or review is not None
            or merge is not None
            or journal
            or backfill is not None
        ),
        "paused": paused,
        "plan": plan,
        "claim": claim,
        "agents": agents,
        "session": session,
        "review": review,
        "merge": merge,
        "journal": journal,
        "fleet": fleet,
        "backfill": backfill,
        "worker": worker,
        "waiting": waiting,
    }
    return doc


def _merge_line(merge):
    checks = merge.get("checks", []) if isinstance(merge, dict) else []
    counts: dict = {}
    for check in checks:
        status = check.get("status", "?")
        counts[status] = counts.get(status, 0) + 1
    summary = ", ".join(f"{count} {status}" for status, count in counts.items())
    head = f"pr {merge['pr']}, " if isinstance(merge, dict) and merge.get("pr") else ""
    return f"merge: {head}{len(checks)} checks" + (f": {summary}" if summary else "")


def render_text(doc):
    """The ticket's joined answer as human text. Pure."""
    lines = [f"{doc['repo']}#{doc['number']}"]
    if doc.get("paused") is not None:
        lines.append(f"paused: {doc['paused']}")
    fleet = doc.get("fleet")
    if isinstance(fleet, dict):
        if "error" in fleet:
            error = fleet["error"]
            if not isinstance(error, str) or not error:
                error = "unknown starvation reading"
            lines.append(f"fleet: {error}")
        elif isinstance(fleet.get("episode"), dict):
            episode = fleet["episode"]
            detail = episode.get("detail")
            fix = episode.get("fix")
            if not isinstance(detail, str) or not detail:
                detail = "unknown starvation reading"
            lines.append(f"fleet: {detail}")
            if isinstance(fix, str) and fix:
                lines.append(f"  fix: {fix}")
    if not doc["known"]:
        lines.append(
            "unknown ticket: no plan row, claim, agent, session,"
            " review, merge check or journal entry"
        )
    plan = doc.get("plan")
    if plan is None:
        lines.append("plan: none")
    else:
        lines.append(f"plan: {plan['project']} {plan['verdict']} ({plan['reason']})")
    backfill = doc.get("backfill")
    if isinstance(backfill, str) and backfill:
        lines.append(f"backfill: {backfill}")
    waiting = doc.get("waiting")
    if isinstance(waiting, dict) and waiting.get("reason"):
        line = f"waiting: {waiting['reason']}, retried each pass"
        if isinstance(waiting.get("age_s"), int) and not isinstance(waiting.get("age_s"), bool):
            line += f" (waiting {waiting['age_s']}s)"
        lines.append(line)
    claim = doc.get("claim")
    if claim is None:
        lines.append("claim: none")
    else:
        lines.append(
            f"claim: {claim['agent']} on {claim['host']},"
            f" age {claim.get('age_s', '?')}s (epoch {claim['epoch']})"
        )
    agents = doc.get("agents") or []
    if not agents:
        lines.append("agents: none")
    else:
        lines.append("agents:")
        for entry in agents:
            note = f": {entry['note']}" if entry.get("note") else ""
            lines.append(
                f"  {entry.get('id')} {entry.get('state')} {entry.get('role') or '-'}{note}"
                f" (age {entry.get('age_s', '?')}s)"
            )
    worker = doc.get("worker")
    if isinstance(worker, dict) and worker.get("outcome"):
        line = (
            f"worker failed: {worker['outcome']}, "
            f"resumed {worker.get('resumed', 0)} of {worker.get('of', '?')}"
        )
        wait = worker.get("next_in_s")
        if isinstance(wait, (int, float)) and not isinstance(wait, bool):
            line += f", next try in {needsyou.format_span(wait)}"
        lines.append(line)
    session = doc.get("session")
    if session is None:
        lines.append("session: none")
    else:
        lines.append(
            f"session: {session['path']} ({session.get('role') or '-'}"
            f" gen {session.get('gen')}, age {session.get('age_s', '?')}s)"
        )
    review = doc.get("review")
    if review is None:
        lines.append("review: none")
    else:
        line = f"review: {review.get('verdict')} by {review.get('reviewer')} (commit {review.get('commit')})"
        if review.get("at") is not None:
            line += f" at {review.get('at')}"
        lines.append(line)
    merge = doc.get("merge")
    if merge is None:
        lines.append(f"merge: unavailable ({MERGE_UNAVAILABLE})")
    else:
        lines.append(_merge_line(merge))
        for check in merge.get("checks", []):
            lines.append(f"  {check.get('name')} {check.get('status')}: {check.get('detail')}")
    journal = doc.get("journal") or []
    if not journal:
        lines.append("journal: none")
    else:
        lines.append(f"journal (last {len(journal)}):")
        for row in journal:
            lines.append(f"  {json.dumps(row, sort_keys=True)}")
    return "\n".join(lines) + "\n"


def render_json(doc):
    """The ticket's joined answer as a JSON document. Pure."""
    return json.dumps(doc, sort_keys=True) + "\n"


def read_ticket_journal(trackers, number, last, *, directory=None, live_path=None):
    """The last `last` drive journal rows naming the ticket. Reads only.

    Live file first by name order would lose history, so archives
    (`journal-YYYY-MM-DD.jsonl`) read before the live file and the
    union filters on the journal's own `ticket` spelling. Unparseable
    lines drop out, like the served journal read, so a hand edit
    never breaks the answer.
    """
    from korapy import drivestate

    base = directory or drivestate.drive_dir()
    try:
        names = sorted(
            name
            for name in os.listdir(base)
            if name.startswith(drivestate.JOURNAL_ARCHIVE_PREFIX) and name.endswith(".jsonl")
        )
    except FileNotFoundError:
        names = []
    except OSError as problem:
        raise SetupError(f"cannot list the journal archives in {base}: {problem}") from None
    candidates = [os.path.join(base, name) for name in names]
    candidates.append(live_path or drivestate.journal_path(base))
    want = {f"{tracker}#{number}" for tracker in trackers}
    rows = []
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        except FileNotFoundError:
            continue
        except OSError as problem:
            raise SetupError(f"cannot read the journal file {path}: {problem}") from None
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("ticket") in want:
                rows.append(row)
    return rows[-last:] if last else []


@dataclass(frozen=True)
class Seams:
    """Every reader `cmd_why` joins, injected for tests.

    `setup` opens the store, loads the projects, their
    short-to-tracker pairs and the pass forge; each reader takes that
    setup plus the resolved spellings. `now` stamps every age. The
    production plan row gates through the same pulls index and the
    setup forge, like `--plan`; the production merge reader still
    reports no rows: the merge checks need their own read, which
    `why` never runs.
    """

    setup: Callable[[], Setup]
    plan_row: Callable[[Setup, list, int], object]
    claim: Callable[[Setup, list, int], object]
    agents: Callable[[Setup, str, int, list, str], list]
    session: Callable[[Setup, str, int], object]
    review: Callable[[Setup, str, int], object]
    merge: Callable[[Setup, str, int], object]
    journal: Callable[[Setup, list, int, int], list]
    now: Callable[[], float]
    #: The fleet starvation reading (`doctor.load_starvation_view` in
    #: production, plain data in tests): None reads as no fleet line.
    starvation: Callable[[], object] = lambda: None
    #: The backfill line for a held ticket
    #: (`_production_backfill` in production, plain data in tests):
    #: None reads as no backfill line.
    backfill: Callable[[Setup, list, int, object], object] = lambda _s, _t, _n, _p: None
    #: The worker-failure line data for a ticket whose worker run ended
    #: failed work (`_production_worker` in production, plain data in
    #: tests): None reads as no worker line.
    worker: Callable[[Setup, str, int, list, str], object] = lambda _s, _r, _n, _t, _l: None


def _production_forge(resolved=None):
    """The pass forge `drive --plan` gates the default branch through.

    Built like the plan path's own forge, so `why` and `--plan` gate
    the same rows on the same readings. `resolved` is the already
    loaded host settings (None loads them): the forge shares the
    setup's single settings read, so the branch gate and the load
    gate never see different configs. A builder (not a value) so
    tests inject a double without touching the network.
    """
    from korapy.drivehub import in_pass_forge

    if resolved is None:
        resolved = settings.load(root=None)
    return in_pass_forge(resolved=resolved)


def _production_setup():
    try:
        store = board.open_store()
    except board.StoreError as problem:
        raise SetupError(str(problem)) from None
    moment = time.time()
    try:
        inputs, note, problem = drive.production_plan_inputs(now=moment)
    except (
        board.StoreError,
        sqlite3.Error,
        settings.SettingsError,
        registry.RegistryError,
    ) as problem:
        store.close()
        raise SetupError(str(problem)) from None
    if problem is not None:
        store.close()
        raise SetupError(problem)
    try:
        resolved = settings.load(root=None)
    except settings.SettingsError as problem:
        store.close()
        raise SetupError(str(problem)) from None
    try:
        forge = _production_forge(resolved)
    except settings.SettingsError as problem:
        store.close()
        raise SetupError(str(problem)) from None
    try:
        load_per_cpu, max_load_factor, max_unknown_passes = drive.production_load_inputs(resolved)
    except (settings.SettingsError, drive.admission.LimitsError) as problem:
        store.close()
        raise SetupError(str(problem)) from None
    unknown_passes = drive.next_unknown_streak(
        drive.load_unknown_streak(drive.unknown_streak_path()), load_per_cpu
    )
    registered = inputs["registered"]
    pairs = [
        (short, tracker)
        for project_map in inputs["repo_map"].values()
        for short, tracker in project_map.items()
    ]
    try:
        paused = drive.pause_reason(
            drive.pause_path(), freeze.freeze_path(), hard_path=drive.hard_pause_path()
        )
    except (OSError, freeze.FreezeError) as problem:
        store.close()
        raise SetupError(f"cannot read the pause file: {problem}") from None
    return Setup(
        store=store,
        registered=registered,
        pairs=pairs,
        inputs=inputs,
        note=note,
        paused=paused,
        forge=forge,
        load_per_cpu=load_per_cpu,
        max_load_factor=max_load_factor,
        unknown_passes=unknown_passes,
        max_unknown_passes=max_unknown_passes,
        close=store.close,
    )


def _production_plan_row(setup, trackers, number):
    inputs = setup.inputs
    if not isinstance(inputs, dict):
        raise SetupError("the plan gate could not run")
    resolved = inputs.get("resolved", {})
    if not isinstance(resolved, dict):
        raise SetupError("the plan gate could not run")
    index_for, problem = drive.production_pull_index(setup.registered or [], resolved)
    if problem is not None:
        raise SetupError(problem)
    out, err = io.StringIO(), io.StringIO()
    table, _problems, _calls, _limited, _branch, _branch_map, fatal = drive.plan_rows(
        setup.store,
        out,
        err,
        label="plan",
        now=time.time(),
        projects_fn=lambda: setup.registered,
        live=None,
        limits=None,
        quotas=None,
        ledger=None,
        read_labels=None,
        hold_label=None,
        pool=None,
        agent_states=inputs["agent_states"],
        finished_for=inputs["finished_for"],
        agent_roles=inputs["agent_roles"],
        agent_tickets=inputs["agent_tickets"],
        live_units=inputs["live_units"],
        repo_map=inputs["repo_map"],
        review_reader=inputs["review_reader"],
        driven=inputs["driven"],
        forge=setup.forge,
        held_worktrees=inputs["held_worktrees"],
        load_per_cpu=getattr(setup, "load_per_cpu", None),
        max_load_factor=getattr(setup, "max_load_factor", None),
        unknown_passes=getattr(setup, "unknown_passes", 0),
        max_unknown_passes=getattr(setup, "max_unknown_passes", None),
        worker_resumes=inputs.get("worker_resumes"),
        index_for=index_for,
        operators=inputs.get("operators"),
    )
    if fatal is not None or table is None:
        detail = err.getvalue().strip() or out.getvalue().strip()
        prefix = "korapy drive: "
        if detail.startswith(prefix):
            detail = detail[len(prefix) :]
        raise SetupError(detail or "the plan gate could not run")
    for row in table:
        if row.number == number and row.repo in trackers:
            return {
                "project": row.project,
                "verdict": row.verdict,
                "kind": row.kind,
                "reason": row.reason,
            }
    return None


def _production_claim(setup, trackers, number):
    for tracker in trackers:
        found = setup.store.claim_of(tracker, number)
        if found is not None:
            return {
                "agent": found.agent,
                "host": found.host,
                "epoch": found.epoch,
                "claimed_at": found.claimed_at,
            }
    return None


def _production_agents(setup, repo, number, trackers, local):
    want = {repo, local, *trackers}
    moment = time.time()
    rows = []
    for entry, state in registry.visible(moment, trees=registry.host_trees()):
        held = registry.ticket_of(entry)
        if held is None:
            continue
        held_repo, held_number = held
        if held_number == number and held_repo in want:
            rows.append(
                {
                    "id": entry.get("id"),
                    "state": state,
                    "role": entry.get("role"),
                    "outcome": entry.get("outcome"),
                    "note": entry.get("note") or "",
                    "last_seen": entry.get("last_seen"),
                }
            )
    return rows


def _host_worker_limits():
    """The host worker-resume limits, fail-soft. Reads only.

    `why` never fails on resume settings: a broken host file reads as
    the drive defaults, while the drive pass itself still fails closed
    on the same values. Resolves through the one helper the drive
    pass uses (`drive.worker_setting` over `settings.load`), so the
    two readers never disagree on a customized host.
    """
    try:
        resolved = settings.load(root=None)
    except Exception:
        resolved = None
    return (
        drive.worker_setting(resolved, "drive.worker_resume_max", drive.DEFAULT_WORKER_RESUME_MAX),
        drive.worker_setting(
            resolved,
            "drive.worker_resume_backoff_s",
            drive.DEFAULT_WORKER_RESUME_BACKOFF_S,
        ),
    )


def _production_worker(setup, repo, number, trackers, local):
    """The worker-failure line data, or None. Reads only.

    Joins the ticket's finished registry entries (the newest failed
    worker run), the worker-resume state and the host resume limits, so
    `why` counts the retries the loop has spent. Any unreadable input
    reads as no line, never failing `why`.
    """
    resume_max, backoff_s = _host_worker_limits()
    try:
        saved = drive.load_worker_resumes(drive.worker_resume_path())
    except Exception:
        saved = {}
    try:
        claim = _production_claim(setup, trackers, number)
    except Exception:
        claim = None
    holder = claim.get("agent") if isinstance(claim, dict) else ""
    try:
        agents = _production_agents(setup, repo, number, trackers, local)
    except Exception:
        return None
    moment = time.time()
    return worker_section(
        agents,
        saved,
        spellings=[repo, local, *trackers],
        number=number,
        holder=holder,
        resume_max=resume_max,
        backoff_s=backoff_s,
        now=moment,
    )


def _production_session(setup, local, number):
    try:
        leaves = prompts.ticket_sessions(local, number)
    except paths.PathError:
        return None
    best = None
    for leaf in leaves:
        try:
            mtime = os.path.getmtime(leaf.path)
        except OSError:
            continue
        if best is None or mtime > best[0]:
            best = (mtime, leaf)
    if best is None:
        return None
    mtime, leaf = best
    return {"path": leaf.path, "role": leaf.role, "gen": leaf.gen, "mtime": mtime}


def _production_review(setup, local, number):
    try:
        record = reviewrecord.latest_record(local, number)
    except paths.PathError:
        return None
    if record is None:
        return None
    kept = {
        "verdict": record.get("verdict"),
        "reviewer": record.get("reviewer"),
        "commit": record.get("commit"),
    }
    stamp = record.get("at")
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        kept["at"] = stamp
    return kept


def _production_merge(setup, repo, number):
    return None


def _production_journal(setup, trackers, number, last):
    return read_ticket_journal(trackers, number, last)


def _production_starvation():
    from korapy import doctor

    try:
        return doctor.load_starvation_view()
    except (OSError, paths.PathError) as problem:
        return {"error": f"starvation check unavailable: {problem}"}


def _project_backfill_config(setup, repo):
    """The backfill config for the project driving `repo`, else no line.

    The one resolver (`backfill.resolve_config`) over the same layers
    the pass reads for that project (the host config, then its ops
    root), so `why` reports what the pass would act on. The config
    and the hold label come from one snapshot (`backfill.load_settings`),
    one read per file; the area limits of the full line are a separate
    intended read, through the pass's own `area_configs_for`. `why` never
    fails on backfill settings: an undriven repo, an unloadable
    project file or a mislayered key all read as no line, while the
    drive pass itself fails closed on the same values.
    """
    inputs = getattr(setup, "inputs", None)
    if not isinstance(inputs, dict):
        return None, None
    name = drive.driving_project(inputs.get("driven"), repo)
    if not name:
        return None, None
    roots = {
        getattr(project, "name", ""): getattr(project, "root", "")
        for project in (getattr(setup, "registered", None) or [])
    }
    root = roots.get(name)
    if not root:
        return None, None
    try:
        resolved = backfill.load_settings(root)
        config = backfill.resolve_config(resolved)
    except (backfill.BackfillError, settings.SettingsError, paths.PathError):
        return None, None
    hold_label = resolved["board.hold_label"]
    if not isinstance(hold_label, str) or not hold_label:
        hold_label = None
    return config, hold_label


def _production_backfill(setup, trackers, number, plan):
    """The backfill line for a held ticket from the store rows, else None.

    Read-only: store rows plus local pass context (the registry
    live set, the admission limits, the day count, the branch forge
    and the last pass summary), never the tracker. Any unreadable
    input reads as no line, and any unresolvable pass context falls
    back to the static verdict, so a missing store or project file
    never fails `why`.
    """
    try:
        rows = setup.store.items(state="open")
    except Exception:
        return None
    want = set(trackers or ())
    mine = None
    keys = []
    for item in rows or ():
        repo = getattr(item, "repo", "")
        if repo not in want:
            continue
        try:
            num = int(getattr(item, "number", 0))
        except (TypeError, ValueError):
            continue
        title = getattr(item, "title", "")
        body = getattr(item, "body", "")
        keys.append(
            backfill.OpenTicket(
                repo=repo,
                number=num,
                title=title if isinstance(title, str) else "",
                body_hash=backfill.body_hash(body),
            )
        )
        if num == number and mine is None:
            mine = item
    if mine is None:
        return None
    config, hold_label = _project_backfill_config(setup, getattr(mine, "repo", ""))
    if config is None or not config.enabled:
        return None
    labels = getattr(mine, "labels", None) or ()
    if (hold_label or backfill.iface.HOLD_LABEL) not in list(labels):
        return None
    label_priority = getattr(mine, "priority", "")
    extra = getattr(mine, "extra", None)
    priority = backfill.iface.priority_class(
        list(labels),
        label_priority if isinstance(label_priority, str) else "",
        extra if isinstance(extra, dict) else None,
    )
    title = getattr(mine, "title", "")
    ticket = backfill.HeldTicket(
        project="",
        repo=mine.repo,
        number=number,
        priority=priority,
        labels=tuple(labels),
        areas=(),
        title=title if isinstance(title, str) else "",
        body_hash=backfill.body_hash(getattr(mine, "body", "")),
    )
    dup_keys = {group.key for group in backfill.duplicate_groups(keys)}
    static = backfill.static_why_line(
        ticket, config, duplicate_keys=dup_keys, hold_label=hold_label
    )
    try:
        return _full_backfill_line(
            setup, mine, rows, config, hold_label=hold_label, duplicate_keys=dup_keys
        )
    except Exception:
        return static


def _last_backfill_proceeding():
    """The last pass's proceeding rows per project.

    Reads the last `backfill-summary` journal event's proceeding
    counts; anything unreadable (or an event written before the
    proceeding counts existed) reads no proceeding rows, so the
    verdict falls back to the other pass context instead of
    claiming room it cannot see.
    """
    try:
        from korapy import doctor

        tail = doctor.load_journal_tail()
    except Exception:
        return {}
    for entry in reversed(tail or ()):
        if not isinstance(entry, dict) or entry.get("event") != backfill.SUMMARY_EVENT:
            continue
        proceeding = entry.get("proceeding")
        if not isinstance(proceeding, dict):
            return {}
        return {
            str(project): count
            for project, count in proceeding.items()
            if isinstance(count, int) and not isinstance(count, bool) and count > 0
        }
    return {}


def _full_backfill_line(setup, mine, rows, config, *, hold_label, duplicate_keys):
    """The pass-context verdict for one held row, else raise to go static.

    Resolves the free slots (registry live set against the admission
    limits), the day count, the branch reading (through the pass
    forge) and the claimed areas from local state, then reports the
    same words the pass would log. Anything unresolvable raises, and
    the caller reports the static verdict instead: a read-only
    command never claims a slot, branch or area reading it cannot
    see.
    """
    from korapy import eligibility

    inputs = getattr(setup, "inputs", None)
    if not isinstance(inputs, dict):
        raise ValueError("no plan inputs to resolve the project")
    project, free_slots, used, branch_ok, claimed, prefix, limits = drive.backfill_ticket_context(
        registered=setup.registered,
        repo_map=inputs.get("repo_map"),
        driven=inputs.get("driven"),
        repo=getattr(mine, "repo", ""),
        rows=rows,
        forge=setup.forge,
    )
    labels = getattr(mine, "labels", None) or ()
    title = getattr(mine, "title", "")
    label_priority = getattr(mine, "priority", "")
    extra = getattr(mine, "extra", None)
    ticket = backfill.HeldTicket(
        project=project,
        repo=getattr(mine, "repo", ""),
        number=int(getattr(mine, "number", 0)),
        priority=backfill.iface.priority_class(
            list(labels),
            label_priority if isinstance(label_priority, str) else "",
            extra if isinstance(extra, dict) else None,
        ),
        labels=tuple(labels),
        areas=tuple(eligibility.area_paths(list(labels), prefix=prefix or "")),
        title=title if isinstance(title, str) else "",
        body_hash=backfill.body_hash(getattr(mine, "body", "")),
        hold=hold_label if isinstance(hold_label, str) else "",
    )
    cap, caps = limits
    return backfill.why_line(
        ticket,
        config,
        free_slots=free_slots,
        proceeding=_last_backfill_proceeding(),
        branch_ok=branch_ok,
        claimed_areas=claimed,
        used_today=used,
        duplicate_keys=duplicate_keys,
        hold_label=hold_label,
        area_limits={project: (cap, caps, prefix)},
    )


def production_seams():
    """The live readers: store, local state and the default-branch gate.

    The plan row gates through the pass forge like `drive --plan`;
    the merge reader still reads nothing.
    """
    return Seams(
        setup=_production_setup,
        plan_row=_production_plan_row,
        claim=_production_claim,
        agents=_production_agents,
        session=_production_session,
        review=_production_review,
        merge=_production_merge,
        journal=_production_journal,
        now=time.time,
        starvation=_production_starvation,
        backfill=_production_backfill,
        worker=_production_worker,
    )


def cmd_why(args, seams=None):
    """Run the `why` verb."""
    seams = seams or production_seams()
    number = args.number
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        print(
            f"korapy why: bad ticket number {args.number!r}: N must be 1 or more", file=sys.stderr
        )
        return USAGE
    repo = str(args.repo or "")
    if not repo:
        print("korapy why: bad ticket: the repo name is blank", file=sys.stderr)
        return USAGE
    last = (
        args.last
        if isinstance(args.last, int) and not isinstance(args.last, bool)
        else DEFAULT_LAST
    )
    if last < 1:
        print(f"korapy why: --last must be 1 or more, got {args.last!r}", file=sys.stderr)
        return USAGE
    try:
        setup = seams.setup()
    except SetupError as problem:
        print(f"korapy why: {problem}", file=sys.stderr)
        return USAGE
    try:
        try:
            trackers, local = resolve(repo, setup.pairs)
        except ValueError as problem:
            print(f"korapy why: {problem}", file=sys.stderr)
            return USAGE
        if setup.note is not None:
            print(f"korapy why: {setup.note}", file=sys.stderr)
        moment = seams.now()
        plan = seams.plan_row(setup, trackers, number)
        doc = explain(
            repo,
            number,
            paused=setup.paused,
            plan=plan,
            claim=seams.claim(setup, trackers, number),
            agents=seams.agents(setup, repo, number, trackers, local),
            session=seams.session(setup, local, number),
            review=seams.review(setup, local, number),
            merge=seams.merge(setup, repo, number),
            journal=seams.journal(setup, trackers, number, last),
            now=moment,
            fleet=seams.starvation(),
            backfill=seams.backfill(setup, trackers, number, plan),
            worker=seams.worker(setup, repo, number, trackers, local),
        )
    except SetupError as problem:
        print(f"korapy why: {problem}", file=sys.stderr)
        return USAGE
    except (board.StoreError, sqlite3.Error) as problem:
        print(f"korapy why: cannot read local state: {problem}", file=sys.stderr)
        return USAGE
    except (registry.RegistryError, settings.SettingsError) as problem:
        print(f"korapy why: {problem}", file=sys.stderr)
        return USAGE
    finally:
        try:
            setup.close()
        except Exception:
            pass
    if getattr(args, "json", False):
        sys.stdout.write(render_json(doc))
    else:
        sys.stdout.write(render_text(doc))
    return OK if doc["known"] else NO


def add_parser(sub, seams=None):
    """Register `why` on the top-level subparsers."""
    p = sub.add_parser(
        "why", help="explain why one ticket is stuck, from the plan gate and local state"
    )
    p.add_argument("repo", help="the repository's name in korapy.toml")
    p.add_argument("number", type=int, help="the ticket number")
    p.add_argument("--json", action="store_true", help="print the machine-readable document")
    p.add_argument(
        "--last",
        type=int,
        default=DEFAULT_LAST,
        help="journal rows to show (default: %(default)s)",
    )
    p.set_defaults(func=lambda args: cmd_why(args, seams or production_seams()))
