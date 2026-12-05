"""`korapy lane`: take one of the shared test lane's slots and run.

`run` takes one of N slots (lock files under the state dir, released
on exit or a dead holder) and runs the command, waiting in a queue
otherwise, but only when the lane switch opts in (`LANE=1`, or
`KORAPY_LANE=1` in the environment): without it the command runs at
once with one line saying the lane was skipped, so a stray direct
call never queues silently. Past `lanes.wait_s` the waiter leaves
with 75, keeping the public meaning (no free slot, try later). The
command's own exit passes through unchanged, so `make check` sees
the suite's verdict.
"""

import argparse
import math
import os
import time

from korapy import lane

OK, NO_SLOT, USAGE = 0, 75, 4


def _err(text):
    print(f"korapy lane: {text}", file=__import__("sys").stderr)


def _lane_exit(err):
    """The CLI exit for a lane failure: 75 past the deadline, else 4."""
    if isinstance(err, lane.LaneTimeout):
        return NO_SLOT
    return USAGE


def cmd_run(
    args,
    *,
    root=None,
    env=None,
    run=None,
    flock=None,
    release=None,
    sleep=None,
    monotonic=None,
    now=None,
    journal=None,
):
    """Run the verb. Seams default to live; tests pass fakes."""
    from korapy import settings

    argv = list(args.command or [])
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        _err("a command is required: korapy lane run -- CMD [ARGS...]")
        return USAGE
    name = args.name or "tests"
    if "/" in name or name in (".", ".."):
        _err(f"--name {name!r} must be a plain lane name")
        return USAGE
    if not lane.use_lane(env if env is not None else os.environ):
        runner = run or lane.live_run
        code = runner(argv, root or os.getcwd())
        print(
            f"korapy lane: skipped the {name} lane "
            f"(no LANE=1 or KORAPY_LANE=1), ran {' '.join(argv)} at once, exit {code}"
        )
        return code
    try:
        resolved = settings.load(root=root or os.getcwd())
        slots, wait_s = lane.resolve_lane(name, resolved)
    except (lane.LaneError, settings.SettingsError) as err:
        _err(str(err))
        return USAGE
    if args.wait_s is not None:
        try:
            wait_s = float(args.wait_s)
        except (TypeError, ValueError):
            _err(f"--wait-s {args.wait_s!r} must be a number of seconds")
            return USAGE
        if isinstance(args.wait_s, bool) or not math.isfinite(wait_s) or wait_s < 0:
            _err(f"--wait-s {args.wait_s!r} must be a number of zero or more seconds")
            return USAGE
    try:
        result = lane.run_in_lane(
            name,
            argv,
            cwd=root or os.getcwd(),
            env=env,
            slots=slots,
            wait_s=wait_s,
            run=run or lane.live_run,
            flock=flock or lane.live_flock,
            release=release or lane.live_release,
            sleep=sleep or time.sleep,
            monotonic=monotonic or time.monotonic,
            now=time.time() if now is None else now,
            journal=journal,
        )
    except lane.LaneTimeout as err:
        _err(f"no free lane slot after {err.waited_s:.1f}s")
        return NO_SLOT
    except lane.LaneError as err:
        _err(str(err))
        return USAGE
    print(
        f"korapy lane: ran {' '.join(argv)} in {result.duration_s:.1f}s "
        f"after a {result.waited_s:.1f}s wait, exit {result.exit_code}"
    )
    return result.exit_code


def cmd_lane(args, **seams):
    """Dispatch the verb. Tests call `cmd_run` directly with fakes."""
    if args.lane_verb == "run":
        return cmd_run(args, **seams)
    _err(f"unknown lane verb {args.lane_verb!r}")
    return USAGE


def add_parser(sub) -> None:
    """Register `lane` and its verbs on the top-level subparsers."""
    lane_parser = sub.add_parser(
        "lane",
        help="take one of the shared test lane's slots and run",
        description="Take one of the lane's slots and run the command, "
        "waiting in a queue otherwise. Exit 75 past the wait deadline, "
        "4 on usage or configuration; the command's own exit passes through.",
    )
    verbs = lane_parser.add_subparsers(dest="lane_verb", required=True)
    run = verbs.add_parser(
        "run",
        help="take one lane slot and run the command",
    )
    run.add_argument(
        "--name",
        default="tests",
        help="the lane to queue on (default: tests; each distinct name "
        "leaves lock files under the state dir)",
    )
    run.add_argument(
        "--wait-s",
        default=None,
        metavar="SECS",
        help="cap this queue wait in seconds (default: lanes.wait_s)",
    )
    run.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="-- CMD [ARGS...]: the command to run",
    )
    lane_parser.set_defaults(func=cmd_lane)
