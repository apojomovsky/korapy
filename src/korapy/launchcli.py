"""`korapy launch|resume|stop|tail`: the agent verbs over `korapy.launch`.

Exit codes: 0 ok; 1 nothing to stop (no live agent of the ticket at all),
or a resume refused while the ticket carries the hold label (the maintainer
removes the label); 2 already live or race lost, or, for stop, a live
unit this ticket's log does not prove ours was left running (it is named
on stderr and never stopped); 3 systemd or a host unreachable; 4 usage
or configuration error; 75 no free slot.

The production seams are built in one place, `production_seams`, and passed
to `add_parser` as a required argument. A test passes fakes instead.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from typing import NamedTuple

from korapy import (
    admission,
    disk,
    hold,
    host_ledger,
    launch,
    models,
    paths,
    pressure,
    projects,
    prompts,
    resources,
    runtimes,
    settings,
    units,
)
from korapy import tracker as iface
from korapy import worktrees


def _production_board(repo, number):
    """The board store's item for the ticket, or None. Only the CLI builds this."""
    import time

    from korapy import board

    try:
        with board.open_store() as store:
            found, _ = store.item(repo, number, now=time.time())
            return found
    except board.StoreError:
        return None


OK, NOTHING, RACE, USAGE = 0, 1, 2, 4


class Seams(NamedTuple):
    """The subprocess seams the verbs use: a listing, a start, a stop, and the board."""

    list_fn: Callable[[str], list]
    run: Callable[..., object]
    stop_fn: Callable[[str], object]
    #: The ensured host ledger dict. Required: the default is the
    #: production ledger, and tests must never reach it.
    host_ledger_fn: Callable[[], dict]
    #: The board store's item for `(repo, number)`, or None. Read-only; tests pass a fake.
    board_fn: Callable | None = None
    #: The live label read `labels_fn(kind, repo, number) -> list[str]`,
    #: where `kind` is `"issue"` or `"pr"` and `repo` is the tracker repo.
    #: None means there is no way to read labels: the resume refuses
    #: fail-closed, never as "no labels". Tests pass a fake.
    labels_fn: Callable | None = None
    #: `usage(path) -> (total, used, free)` for the disk gate. None means
    #: the production reader. Tests pass a fake.
    usage: Callable | None = None
    #: `pressure_fn() -> pressure.Reading` for the saturation backoff.
    #: None reads as unknown and never blocks; only `production_seams`
    #: sets the live reader. Tests pass a fake or leave it unset.
    pressure_fn: Callable | None = None
    #: The board store for the ticket's profile assignment (an object with
    #: `.item`), or None to open the real store. Tests pass a fake.
    store: object | None = None
    #: The tracker for live re-reads of a stale ticket row, or None to
    #: trust the cached row (the CLI builds the production tracker only
    #: when a profile may resolve). Tests pass a fake.
    tracker: object | None = None
    #: `controllers_read(path)` for the delegated controllers, or None
    #: to read the real file. Only `production_seams` leaves it unset;
    #: tests pass a fake whenever a host budget is set.
    controllers_read: Callable | None = None


def _production_tracker():
    """The live tracker over the production `gh` runner.

    The call log tag is `launch`, apart from the drive loop's own
    `drive`, so `gh-calls` attributes the re-reads on their own.
    The re-reads are productive, so they draw the agent class,
    spending the reserve the loop's own reads stop at.
    Tests drive this helper directly; only the CLI builds the seams.
    """
    from korapy.github import tracker as ghtracker
    from korapy.github import gh

    return ghtracker.GithubTracker(
        lambda args, **kwargs: gh.paced_run_with_reset_wait(
            args, caller="launch", priority=gh.AGENT_PRIORITY, **kwargs
        )
    )


def production_seams() -> Seams:
    """The real seams. Only the CLI builds them; tests never call this."""
    live = _production_tracker()

    def labels_fn(kind, repo, number):
        # A PR is an item in the same issues feed, so both kinds read one way.
        return list(live.item(repo, number).labels)

    return Seams(
        list_fn=lambda prefix: units.list_units(prefix, run=units.default_run),
        run=units.default_run,
        stop_fn=units.systemctl_stop,
        host_ledger_fn=host_ledger.ensure,
        labels_fn=labels_fn,
        usage=disk.production_usage,
        pressure_fn=pressure.production_read,
    )


#: Errors the verbs report as one line on stderr. Anything else is a bug.
KNOWN = (
    admission.LimitsError,
    launch.HeldError,
    launch.LaunchError,
    models.Exhausted,
    projects.ProjectsError,
    prompts.PromptsError,
    resources.LimitsError,
    host_ledger.LedgerError,
    host_ledger.LedgerLocked,
    units.UnitsError,
    worktrees.WorktreeError,
    runtimes.UnknownRuntime,
    settings.SettingsError,
    paths.PathError,
    iface.TrackerError,
)


def _exit_code(err):
    if isinstance(
        err,
        (
            admission.LimitsError,
            launch.LaunchError,
            models.Exhausted,
            projects.ProjectsError,
            prompts.PromptsError,
            resources.LimitsError,
            host_ledger.LedgerError,
            host_ledger.LedgerLocked,
            units.UnitsError,
            iface.TrackerError,
        ),
    ):
        return err.exit_code
    return USAGE


def _root(args):
    root = settings.resolve_root(args.root)
    if not root:
        raise launch.LaunchError(
            f"no {settings.PROJECT_FILE} above the working directory: pass --root"
        )
    return root


def _target(args, flags=None):
    return launch.target(_root(args), args.repo, flags=flags)


def _read_prompt(path):
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as err:
        raise launch.LaunchError(f"cannot read the prompt file: {err.strerror}") from None
    if not text.strip():
        raise launch.LaunchError(f"the prompt file {path} is empty")
    return text


def _read_config(path):
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            config = json.load(handle)
    except (OSError, ValueError) as err:
        raise launch.LaunchError(f"cannot read the runtime config {path}: {err}") from None
    if not isinstance(config, dict):
        raise launch.LaunchError(f"the runtime config {path} must hold a JSON object")
    return config


def _board_title(args, tgt, seams):
    """The ticket title: the board store's item wins, else `--title`.

    An item that is missing, unreadable, or untitled falls through to the
    flag; with neither, the error names the flag.
    """
    board_fn = seams.board_fn or _production_board
    found = board_fn(tgt.repo, args.number)
    title = (found.title if found is not None else "") or args.title
    if not title:
        raise launch.LaunchError(
            f"role {args.role} needs a title: no item {tgt.repo}#{args.number}"
            " in the board store and --title was not given"
        )
    if not isinstance(title, str):
        raise launch.LaunchError("title must be a string")
    return title


def _profile_tracker(seams, args, tgt):
    """The tracker for the ticket's profile assignment, or None.

    The injected fake wins; otherwise the production tracker builds when
    a profile may resolve (a declaration exists or `--profile` names one),
    and a build failure is exit 4. With neither, the ticket layer still
    fails closed on the cached store row (an assignment naming an
    undeclared profile refuses without any live re-read), so no tracker
    is built and origin-less clones keep launching with `--title`.
    The build itself is local (settings plus the tracker factory, no
    network reads); the network only happens on a stale-row re-read.
    """
    if seams.tracker is not None:
        return seams.tracker
    if not tgt.resolved.profiles and not args.profile:
        return None
    from korapy import trackers
    from korapy.github import gh

    # The re-read is productive (it backs an operator launch), so it
    # draws the agent class like the direct launch reads do, spending
    # the reserve the loop's own reads stop at.
    mapping, problem = trackers.production_trackers(
        tgt.root, [tgt.repo], git=worktrees.git, caller="launch", priority=gh.AGENT_PRIORITY
    )
    if problem is not None:
        raise launch.LaunchError(problem)
    return mapping[tgt.repo].tracker


def _overlay_text(tgt):
    """The ops root's `agents.overlay.md`, or "" when it is absent."""
    if not tgt.root:
        return ""
    path = os.path.join(tgt.root, "agents.overlay.md")
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as err:
        raise launch.LaunchError(f"cannot read the agent overlay: {err}") from None


def _role_prompt(args, tgt, seams):
    """A `(workdir, branch) -> text` renderer for the role prompt, and its title.

    `launch` calls the renderer with the worktree and branch it just made,
    so the prompt names the values the agent actually gets.
    """
    title = _board_title(args, tgt, seams)
    agents_md = os.path.join(tgt.clone, "AGENTS.md")
    base = {
        "issue": str(args.number),
        "title": title,
        "checks.test": tgt.resolved["checks.test"],
        "overlay": _overlay_text(tgt),
        "project_agents_md": agents_md if os.path.isfile(agents_md) else "AGENTS.md (none found)",
    }

    # Validate every placeholder and the override before launch makes a
    # worktree: a bad override must not leave a stray branch behind.
    try:
        prompts.render(args.role, {**base, "worktree": "-", "branch": "-"}, ops_root=tgt.root)
    except prompts.PromptsError as err:
        raise launch.LaunchError(str(err)) from None

    def render_prompt(workdir, branch):
        try:
            return prompts.render(
                args.role, {**base, "worktree": workdir, "branch": branch}, ops_root=tgt.root
            )
        except prompts.PromptsError as err:
            raise launch.LaunchError(str(err)) from None

    return render_prompt, title


def cmd_launch(args, seams: Seams) -> int:
    if bool(args.prompt_file) == bool(args.role):
        raise launch.LaunchError("pass exactly one of --role and --prompt-file")
    config = _read_config(args.runtime_config)
    tgt = _target(args)
    tracker = _profile_tracker(seams, args, tgt)
    if args.role:
        prompt, title = _role_prompt(args, tgt, seams)
    else:
        prompt, title = _read_prompt(args.prompt_file), args.title
    unit, workdir, note = launch.launch(
        tgt,
        args.number,
        prompt,
        title=title,
        model=args.model,
        runtime_config=config,
        role=args.role,
        profile=args.profile,
        runtime=args.runtime,
        list_fn=seams.list_fn,
        run=seams.run,
        usage=seams.usage or disk.production_usage,
        host_ledger_fn=seams.host_ledger_fn,
        pressure_fn=seams.pressure_fn,
        store=seams.store,
        tracker=tracker,
        controllers_read=seams.controllers_read,
        started_by=args.started_by,
    )
    print(f"launched {unit} in {workdir}{note}")
    return OK


def cmd_resume(
    args, seams: Seams, *, pause_file=None, hard_pause_file=None, freeze_file=None
) -> int:
    """Run the `resume` verb: a bare call clears a hand-held pause.

    With `REPO N` this resumes the ticket's newest session, as before;
    without them it clears either pause kind (never a pause the freeze
    still owns) through `pausecli`, without touching the launch seams.
    A half ticket or a session resume without `--message` fails closed;
    so does a bare call carrying session flags, instead of silently
    ignoring them. The pause files default to the live host; tests
    pass fakes.
    """
    from korapy import syncli

    if args.repo is None and args.number is None:
        return _cmd_resume_pause(
            args,
            pause_file=pause_file,
            hard_pause_file=hard_pause_file,
            freeze_file=freeze_file,
        )
    if args.repo is None or args.number is None:
        raise launch.LaunchError("korapy resume: REPO and N go together to resume a session")
    if not args.message:
        raise launch.LaunchError("korapy resume: --message is required to resume a session")

    tgt = _target(args)
    tracker_repo, problem = syncli.tracker_repo(tgt.root, tgt.repo, tgt.resolved, worktrees.git)
    if problem is not None:
        raise launch.LaunchError(problem)
    labels_fn = seams.labels_fn

    def read(kind, repo, number):
        if labels_fn is None:
            raise RuntimeError("no label read")
        return labels_fn(kind, repo, number)

    hold_label = tgt.resolved["board.hold_label"]

    def hold_reason_fn(t, n):
        # Linked PRs are not looked up in this ticket.
        return hold.reason(read, (tracker_repo, n), (), hold_label=hold_label)

    unit, workdir, note = launch.resume(
        tgt,
        args.number,
        args.message,
        hold_reason_fn=hold_reason_fn,
        role=args.role,
        model=args.model,
        profile=args.profile,
        runtime=args.runtime,
        list_fn=seams.list_fn,
        run=seams.run,
        usage=seams.usage or disk.production_usage,
        host_ledger_fn=seams.host_ledger_fn,
        pressure_fn=seams.pressure_fn,
        store=seams.store,
        tracker=_profile_tracker(seams, args, tgt),
        controllers_read=seams.controllers_read,
        started_by=args.started_by,
    )
    print(f"resumed as {unit} in {workdir}{note}")
    return OK


def _cmd_resume_pause(args, *, pause_file, hard_pause_file, freeze_file) -> int:
    """Clear a hand-held pause: the bare-`resume` half of `cmd_resume`."""
    from korapy import pausecli

    for flag in ("message", "model", "runtime", "profile", "root"):
        if getattr(args, flag, None) is not None:
            raise launch.LaunchError(
                f"korapy resume: --{flag} needs REPO N; bare `korapy resume` clears a pause"
            )
    if getattr(args, "role", prompts.DEFAULT_ROLE) != prompts.DEFAULT_ROLE:
        raise launch.LaunchError(
            "korapy resume: --role needs REPO N; bare `korapy resume` clears a pause"
        )
    if getattr(args, "started_by", None) is not None:
        raise launch.LaunchError(
            "korapy resume: --started-by needs REPO N; bare `korapy resume` clears a pause"
        )
    return pausecli.cmd_resume(
        args,
        pause_file=pause_file,
        hard_pause_file=hard_pause_file,
        freeze_file=freeze_file,
    )


def cmd_stop(args, seams: Seams) -> int:
    tgt = _target(args)
    stopped = launch.stop(tgt, args.number, stop_fn=seams.stop_fn)
    # Named before the next read, which can fail: a stop is never silent.
    for unit in stopped:
        print(f"stopped {unit}")
    left = launch.unproven(tgt, args.number, list_fn=seams.list_fn)
    if left:
        print(
            f"korapy: live but not proven ours, not stopped: {', '.join(left)}",
            file=sys.stderr,
        )
        return RACE
    if not stopped:
        print("nothing to stop")
        return NOTHING
    return OK


def cmd_tail(args, seams: Seams) -> int:
    if args.last is not None and args.last < 1:
        raise launch.LaunchError("--last must be 1 or more")
    tgt = _target(args)
    launch.tail(tgt, args.number, last=args.last, role=args.role)
    return OK


def _verb(fn, seams: Seams):
    """The verb as `args -> exit code`, one stderr line and the code for a known error."""

    def run(args):
        try:
            return fn(args, seams)
        except KNOWN as err:
            print(f"korapy: {err}", file=sys.stderr)
            return _exit_code(err)

    return run


def _common(p):
    p.add_argument("repo", help="the repository's name in korapy.toml")
    p.add_argument("number", type=int, help="the ticket number")
    p.add_argument(
        "--root", default=None, help="the ops root (default: nearest korapy.toml upward)"
    )


def add_parser(sub, seams: Seams) -> None:
    """Register launch, resume, stop and tail on the top-level subparsers."""
    p = sub.add_parser("launch", help="start an agent on a ticket in its own worktree")
    _common(p)
    p.add_argument("--prompt-file", default=None, help="the prompt the agent starts with")
    p.add_argument(
        "--role",
        default=None,
        choices=list(prompts.ROLES),
        help="render the built-in role prompt instead of reading --prompt-file",
    )
    p.add_argument("--title", default=None, help="the ticket title, to name a new branch")
    p.add_argument("--model", default=None, help="the model the runtime should use")
    p.add_argument(
        "--runtime", default=None, help="the runtime for this launch only (default: the profile's)"
    )
    p.add_argument("--profile", default=None, help="the agent profile for this launch only")
    p.add_argument("--runtime-config", default=None, help="a JSON object file, the runtime config")
    p.add_argument(
        "--started-by",
        default=None,
        help="who starts this agent: loop, coordinator or hand (default: hand)",
    )
    p.set_defaults(func=_verb(cmd_launch, seams))

    p = sub.add_parser(
        "resume",
        help="resume the ticket's newest session in a new unit, or clear a hand-held pause",
    )
    p.add_argument("repo", nargs="?", default=None, help="the repository's name in korapy.toml")
    p.add_argument("number", nargs="?", type=int, default=None, help="the ticket number")
    p.add_argument(
        "--root", default=None, help="the ops root (default: nearest korapy.toml upward)"
    )
    p.add_argument(
        "--message",
        default=None,
        help="what the resumed agent is told (required with REPO N)",
    )
    p.add_argument("--model", default=None, help="the model the runtime should use")
    p.add_argument("--runtime", default=None, help="the runtime for this resume only")
    p.add_argument("--profile", default=None, help="the agent profile for this resume only")
    p.add_argument(
        "--role",
        default=prompts.DEFAULT_ROLE,
        choices=list(prompts.ROLES),
        help="which role's newest session to resume (default: %(default)s)",
    )
    p.add_argument(
        "--started-by",
        default=None,
        help="who resumes this agent: loop, coordinator or hand (default: hand)",
    )
    p.set_defaults(func=_verb(cmd_resume, seams))

    p = sub.add_parser("stop", help="stop the ticket's live agents")
    _common(p)
    p.set_defaults(func=_verb(cmd_stop, seams))

    p = sub.add_parser("tail", help="show the ticket's agent activity")
    _common(p)
    p.add_argument("--last", type=int, default=None, help="only the last K lines")
    p.add_argument(
        "--role",
        default=prompts.DEFAULT_ROLE,
        choices=list(prompts.ROLES),
        help="which role's newest session to show (default: %(default)s)",
    )
    p.set_defaults(func=_verb(cmd_tail, seams))


def run_verb(argv: Sequence[str], seams: Seams) -> int:
    """Parse and run one verb with the given seams. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="korapy")
    sub = parser.add_subparsers(dest="command", required=True)
    add_parser(sub, seams)
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as err:
        return OK if err.code == 0 else USAGE
    return args.func(args)
