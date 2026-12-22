"""`korapy board sweep`: bring every card back in step with its issue.

Runs the board step's own Status sync and missing-issue adopt to
completion, without the per-pass caps: ``--plan`` (the default) lists
each card, the issue state and the move, and changes nothing;
``--apply`` writes under the drive lock. REPO names ``[[repo]]``
entries (or their tracker spelling); with none, every board entry is
swept. Exit codes: 0 nothing to do or applied, 1 drift found in plan
(or only refused reads on apply), 2 the drive lock is held
(``--apply`` only), 3 tracker unreachable, 4 usage or configuration
error.
"""

import argparse
import functools
import os
import sqlite3
import sys
import time

from korapy import board, boardsweep, boardstatus, eligibility, settings, sync
from korapy import tracker as iface
from korapy import trackers
from korapy import syncli

OK, NOTHING, RACE, UNREACHABLE, USAGE = 0, 1, 2, 3, 4

#: Bound on ``--apply`` rounds for one repo: every round fixes at
#: least one card, so a tracker whose adds never appear in the next
#: poll would loop forever without it. Leftovers are reported as
#: lines; the count is generous because real drift is small.
MAX_APPLY_ROUNDS = 50


def _err(text, err):
    print(f"korapy board sweep: {text}", file=err)


def _resolve_names(root, names, *, git):
    """Entry names to sweep, in order, or (None, problem).

    Accepts ``[[repo]]`` entry names and their tracker spellings (the
    doctor names tracker repos); unknown spellings are a usage error.
    """
    try:
        wanted = settings.repo_names(root)
    except settings.SettingsError as problem:
        return None, str(problem)
    if not wanted:
        return None, f"{root}: no [[repo]] entries to sweep"
    if not names:
        return list(wanted), None
    try:
        reverse = syncli.short_to_tracker(root, git)
    except ValueError:
        # An entry the tracker spelling cannot resolve (no explicit
        # repo, no clone origin) degrades to entry names only; the
        # entry itself still reports its own usage error below.
        reverse = {}
    by_tracker = {tracker: name for name, tracker in reverse.items()}
    selected = []
    for name in names:
        if name in wanted:
            entry = name
        elif name in by_tracker:
            entry = by_tracker[name]
        else:
            return None, f"unknown repo {name!r} (not a [[repo]] entry in {root})"
        if entry not in selected:
            selected.append(entry)
    return selected, None


def _tracker_for(entry, tracker_factory):
    """The entry's board tracker, or None with the reason it cannot sweep."""
    if entry.variant != "board" or entry.board is None:
        return None, (
            f"[[repo]] {entry.name}: tracker.variant is {entry.variant!r}:"
            " the sweep needs a board entry with a [repo.board] table"
        )
    entry_tracker = tracker_factory(entry)
    if not trackers.is_board_tracker(entry_tracker):
        return None, (
            f"[[repo]] {entry.name}: the tracker for {entry.tracker_repo} has no board reader"
        )
    return entry_tracker, None


def _production_live(store, *, now=None, path=None):
    """``{(repo, number)}`` with a live agent, or None when unreadable.

    The Status step's live input, rebuilt here so the sweep and the
    loop pass agree on what drifted: the store's claims filtered
    through the one shared resolver the pass feeds ``sync_all``
    (``repomaps.production_status_live_keys``). A ticket counts while
    a live unit works it, or its newest registry entry is live or
    stale (the same aliveness the orphan rule reads), so a card whose
    agent is dying still derives Claimed here instead of flapping
    against the next loop pass. A dead unit listing degrades
    per-source like the pass (the registry inputs survive, with a
    note), instead of collapsing the whole set to unknown. ``path``
    is the registry dir seam tests inject; production reads the host
    registry. Any other host-state failure reads as unknown liveness
    (None): the sweep then keeps today's behavior (every claim
    counts) and names the cause, so a stale card is never demoted on
    partial knowledge.
    """
    try:
        from korapy import projects, repomaps

        registered = projects.load_all()
        claims = store.claims_all()
        live, note = repomaps.production_status_live_keys(
            registered, claims, now=time.time() if now is None else now, path=path
        )
    except Exception as problem:  # noqa: BLE001 - any host-state failure degrades
        print(
            f"korapy board sweep: live state unreadable ({problem}), claims read as live",
            file=sys.stderr,
        )
        return None
    if note is not None:
        print(f"korapy board sweep: {note}", file=sys.stderr)
    return live


def _repo_hold_label(entry_name, *, root):
    """The ``board.hold_label`` for one ``[[repo]]`` entry. Pure read.

    The sweep resolves each repo's own label through the one
    settings read, so a project with a non-default label derives
    Status on its own hold the way the loop pass does. A broken
    setting raises ``settings.SettingsError`` for the caller to
    report as a usage error.
    """
    return settings.load(root=root, repo=entry_name)["board.hold_label"]


def _plan_repo(entry, entry_tracker, *, store, now, pulls_max_calls, live=None, root=None):
    """List the repo's drift moves without writing.

    Returns ``(moves, notes, blocked, kind)``: ``blocked`` is the
    outage, rejection or usage line when the sweep cannot run for this
    repo at all (``moves`` and ``notes`` are empty then), and ``kind``
    is ``"outage"``, ``"refused"``, ``"usage"`` or ``""``. ``live``
    holds the ``(repo, number)`` keys with a live agent, or None when
    liveness is unknown (every claim counts): only live claims derive
    Claimed. ``root`` adds the ops root's project file to the
    schema-age setting.
    """
    repo = entry.tracker_repo
    try:
        hold_label = _repo_hold_label(entry.name, root=root)
    except settings.SettingsError as err:
        return (), (), f"{repo}: {err}", "usage"
    try:
        schema = sync.cached_board_schema(store, entry_tracker, repo, now=now, root=root)
    except iface.TrackerRejected as err:
        return (), (), f"{repo}: {err}", "refused"
    except settings.SettingsError as err:
        return (), (), f"{repo}: {err}", "usage"
    except (iface.TrackerError, ValueError) as err:
        return (), (), f"{repo}: {err}", "outage"
    cards = []
    after = None
    try:
        while True:
            page, resume = entry_tracker.poll(schema, after=after, max_pages=entry.max_pages)
            cards.extend(page)
            if resume is None:
                break
            after = resume
    except iface.TrackerRejected as err:
        return (), (), f"{repo}: {err}", "refused"
    except iface.TrackerError as err:
        return (), (), f"{repo}: {err}", "outage"
    # NOTE: the store reads below raise board.StoreError on corrupt
    # rows; sweep_root turns those into the repo's usage error.
    claims_by_key = eligibility.claim_starts(
        store,
        [
            card
            for card in cards or ()
            if getattr(card, "kind", "issue") == "issue" and card.state != "closed"
        ],
    )
    resolved = sync.status_pulls(
        entry_tracker,
        schema,
        repo,
        cards,
        pulls_max_calls=pulls_max_calls,
        uncapped=True,
        claims_by_key=claims_by_key,
        now=now,
    )
    normed = boardsweep.poll_cards(cards)
    present = {(card.repo, card.number) for card in normed}
    claims = set()
    records = {}
    for card in normed:
        key = (card.repo, card.number)
        if card.state != "closed" and store.claim_of(card.repo, card.number) is not None:
            claims.add(key)
        records[key] = store.status_set_of(card.repo, card.number)
    claims = boardsweep.live_claims(claims, live)
    open_cards = boardsweep.store_cards(store.items(repo=repo, state="open"))
    missing = boardsweep.missing_moves(open_cards, present=present, now=now)
    setup = resolved.setup
    if setup is None:
        return tuple(missing), (), "", ""
    names = boardstatus.option_names(setup[3].options)
    ids = dict(setup[2])
    limited = resolved.rate_limited
    if limited is not None:
        pulls, merged, pulls_error = (
            None,
            None,
            (f"board pulls rate limited, retry after {limited.retry_after:g}s ({limited})"),
        )
    else:
        pulls, merged, pulls_error = resolved.pulls, resolved.merged, resolved.pulls_error
    moves, notes = boardsweep.status_moves(
        normed,
        names=names,
        ids=ids,
        claims=claims,
        records=records,
        pulls=pulls,
        pulls_error=pulls_error,
        merged=merged,
        now=now,
        held=sync._held_keys(cards, hold_label),
    )
    return tuple(moves) + tuple(missing), tuple(notes), "", ""


def _apply_repo(
    entry,
    entry_tracker,
    *,
    store,
    out,
    err,
    now,
    pulls_max_calls,
    live=None,
    max_rounds=MAX_APPLY_ROUNDS,
    root=None,
):
    """Sweep one repo to completion. Returns ``(applied, problem)``.

    Runs the board step uncapped until a round fixes nothing: the
    recorded drift flags reconcile every round, so the last round
    proves the repo clean. ``applied`` counts the cards fixed;
    ``problem`` is ``"outage"``, ``"refused"``, ``"failed"`` (only
    per-card failures, retried next pass), ``"usage"`` (a broken
    setting) or ``""`` after the printed lines. At most ``max_rounds``
    rounds run: a tracker whose adds never appear in the next poll
    makes every round look like progress, so the cap stops the sweep
    and the leftover moves are reported as lines instead of hammering
    the tracker. ``root`` adds the ops root's project file to the
    schema-age setting.
    """
    repo = entry.tracker_repo
    try:
        hold_label = _repo_hold_label(entry.name, root=root)
    except settings.SettingsError as problem:
        _err(f"{repo}: {problem}", err)
        return 0, "usage"
    try:
        schema = sync.cached_board_schema(store, entry_tracker, repo, now=now, root=root)
    except iface.TrackerRejected as problem:
        _err(f"{repo}: {problem}", err)
        return 0, "refused"
    except settings.SettingsError as problem:
        _err(f"{repo}: {problem}", err)
        return 0, "usage"
    except (iface.TrackerError, ValueError) as problem:
        _err(f"{repo}: {problem}", err)
        return 0, "outage"
    applied = 0
    problem = ""
    failed = False
    seen_lines: set = set()
    for _ in range(max(1, max_rounds)):
        # NOTE: row failures land in the result lines, never raise; a
        # store error here escapes to sweep_root, which counts usage.
        result = sync.sync_board_repo(
            store,
            entry_tracker,
            schema,
            repo,
            operators=list(entry.operators),
            now=now,
            max_pages=entry.max_pages,
            pulls_max_calls=pulls_max_calls,
            live=live,
            uncapped=True,
            hold_label=hold_label,
        )
        for line in result.errors:
            if line not in seen_lines:
                seen_lines.add(line)
                _err(line, err)
        for line in result.refused + result.adopt_errors + result.status_errors:
            if line not in seen_lines:
                seen_lines.add(line)
                _err(line, err)
        for line in result.store_errors:
            if line not in seen_lines:
                seen_lines.add(line)
                _err(line, err)
        for ref in result.adopted:
            out.write(f"added {ref} to the board\n")
        for ref in result.status_written:
            out.write(f"set Status on {ref}\n")
        applied += len(result.adopted) + len(result.status_written)
        failed = failed or bool(result.adopt_errors or result.status_errors)
        if result.errors or result.refused or result.store_errors:
            problem = "outage" if (result.errors or result.store_errors) else "refused"
            break
        if not result.adopted and not result.status_written:
            break
    else:
        leftover, notes, blocked, _ = _plan_repo(
            entry,
            entry_tracker,
            store=store,
            now=now,
            pulls_max_calls=pulls_max_calls,
            live=live,
            root=root,
        )
        if blocked:
            _err(blocked, err)
        for move in leftover:
            _err(boardsweep.format_move(move), err)
        for note in notes:
            _err(note, err)
        _err(f"{repo}: sweep stopped after {max_rounds} rounds with drift remaining", err)
    if not problem and failed:
        problem = "failed"
    return applied, problem


def sweep_root(
    root,
    names,
    *,
    entry_factory,
    tracker_factory,
    open_store,
    out,
    err,
    now,
    plan,
    pulls_max_calls=None,
    live=None,
    git=None,
    lock,
    lock_path,
    production_live=False,
) -> int:
    """Sweep every named board entry. All seams injected; exit codes follow the module docstring.

    ``entry_factory`` maps an entry name to its plain-data
    ``SetupEntry`` (``ValueError`` names the entry's usage error),
    ``tracker_factory`` builds its board tracker, and ``open_store``
    opens the board store once for the whole run. ``live`` holds the
    ``(repo, number)`` keys with a live agent, or None when liveness
    is unknown (every claim counts): only live claims derive Claimed.
    ``production_live`` rebuilds that set from the host (units plus
    the registry, through the same resolver the pass uses) when no
    set was injected: production passes it, tests inject ``live``
    instead. ``lock`` is the
    drive-lock seam (``drivestate.drive_lock``, taking ``lock_path`` from
    the one resolver ``drivestate.lock_path``), required for ``--apply``:
    the whole apply pass runs under it, so a timer drive pass running
    the board step cannot adopt and write against the same partial
    view; a held lock refuses with exit 2 naming the holder, and a
    missing lock fails closed with exit 4 instead of writing
    unguarded. The plan stays lock-free and never touches the seam.
    Every named entry is attempted, in entry order; a per-entry
    failure of any kind is recorded while the loop continues with the
    next entry. A usage error anywhere exits 4; an outage with nothing
    applied exits 3; only per-card failures with nothing applied, a
    refused read with nothing applied, or drift in plan mode exits 1.
    """
    if plan:
        return _sweep_body(
            root,
            names,
            entry_factory=entry_factory,
            tracker_factory=tracker_factory,
            open_store=open_store,
            out=out,
            err=err,
            now=now,
            plan=plan,
            pulls_max_calls=pulls_max_calls,
            live=live,
            git=git,
            production_live=production_live,
        )
    if lock is None:
        _err("cannot sweep without the drive lock: refusing unguarded", err)
        return USAGE
    from korapy import drivestate

    try:
        with lock(lock_path):
            return _sweep_body(
                root,
                names,
                entry_factory=entry_factory,
                tracker_factory=tracker_factory,
                open_store=open_store,
                out=out,
                err=err,
                now=now,
                plan=plan,
                pulls_max_calls=pulls_max_calls,
                live=live,
                git=git,
                production_live=production_live,
            )
    except drivestate.LockHeld as held:
        _err(str(held), err)
        return RACE
    except drivestate.LockError as problem:
        _err(str(problem), err)
        return USAGE


def _sweep_body(
    root,
    names,
    *,
    entry_factory,
    tracker_factory,
    open_store,
    out,
    err,
    now,
    plan,
    pulls_max_calls=None,
    live=None,
    git=None,
    production_live=False,
) -> int:
    """The resolve, sweep and report behind `sweep_root`: runs unlocked."""
    selected, problem = _resolve_names(root, names, git=git)
    if problem is not None:
        _err(problem, err)
        return USAGE
    try:
        store = open_store()
    except board.StoreError as exc:
        _err(str(exc), err)
        return USAGE
    usage = False
    outage = False
    refused = False
    failed = False
    drifted = False
    applied_total = 0
    with store:
        if production_live and live is None:
            live = _production_live(store, now=now)
        for name in selected:
            try:
                entry = entry_factory(name)
            except ValueError as exc:
                _err(str(exc), err)
                usage = True
                continue
            entry_tracker, reason = _tracker_for(entry, tracker_factory)
            if reason is not None:
                _err(reason, err)
                usage = True
                continue
            try:
                if plan:
                    moves, notes, blocked, kind = _plan_repo(
                        entry,
                        entry_tracker,
                        store=store,
                        now=now,
                        pulls_max_calls=pulls_max_calls,
                        live=live,
                        root=root,
                    )
                    if blocked:
                        _err(blocked, err)
                        if kind == "refused":
                            refused = True
                        elif kind == "usage":
                            usage = True
                        else:
                            outage = True
                        continue
                    for move in moves:
                        out.write(boardsweep.format_move(move) + "\n")
                    for note in notes:
                        out.write(note + "\n")
                    if moves:
                        drifted = True
                else:
                    applied, problem = _apply_repo(
                        entry,
                        entry_tracker,
                        store=store,
                        out=out,
                        err=err,
                        now=now,
                        pulls_max_calls=pulls_max_calls,
                        live=live,
                        root=root,
                    )
                    applied_total += applied
                    if problem == "outage":
                        outage = True
                    elif problem == "refused":
                        refused = True
                    elif problem == "usage":
                        usage = True
                    elif problem == "failed":
                        failed = True
            except (board.StoreError, sqlite3.Error) as exc:
                _err(f"{entry.tracker_repo}: {exc}", err)
                usage = True
                continue
    if usage:
        return USAGE
    if outage and applied_total == 0 and not drifted:
        return UNREACHABLE
    if drifted or refused or (failed and applied_total == 0):
        return NOTHING
    return OK


def cmd_sweep(args: argparse.Namespace) -> int:
    from korapy import drivestate

    root = settings.find_root(os.getcwd())
    if root is None:
        _err("no korapy.toml above here", sys.stderr)
        return USAGE
    return sweep_root(
        root,
        args.repo,
        entry_factory=functools.partial(trackers.setup_entry, root, git=syncli.git),
        tracker_factory=functools.partial(trackers.setup_tracker, caller="board"),
        open_store=board.open_store,
        out=sys.stdout,
        err=sys.stderr,
        now=time.time(),
        plan=not args.apply,
        git=syncli.git,
        lock=drivestate.drive_lock,
        lock_path=drivestate.lock_path(),
        production_live=True,
    )


def add_parser(sub) -> None:
    """Register `board` on the top-level subparsers."""
    parser = sub.add_parser("board", help="the project board keeps and fixes")
    verbs = parser.add_subparsers(dest="board_verb", required=True)
    p = verbs.add_parser(
        "sweep",
        help="bring every card back in step with its issue, to completion",
    )
    p.add_argument(
        "repo",
        nargs="*",
        default=[],
        help="the [[repo]] entries to sweep (default: every board entry)",
    )
    group = p.add_mutually_exclusive_group()
    group.add_argument(
        "--plan",
        action="store_true",
        help="list each card, the issue state and the move; changes nothing (default)",
    )
    group.add_argument(
        "--apply",
        action="store_true",
        help="write the moves until the board is clean",
    )
    p.set_defaults(func=cmd_sweep)
