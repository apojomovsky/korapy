"""`korapy answer`: answer a ticket awaiting a decision.

One verb: posts the maintainer's answer as a comment carrying the
marker line, removes `needs-decision`, and leaves the refresh to the
next `korapy sync` (or drive pass), through the same tracker seam the
rest of korapy uses. Tests inject the tracker factory.

Exit codes: 0 answered (or already answered), 1 the ticket carries no
`needs-decision` label, 3 the tracker is unreachable, 4 usage.
"""

import argparse
import os
import sys

from korapy import answer

OK, NOTHING, UNREACHABLE, USAGE = 0, 1, 3, 4


def _err(text):
    print(f"korapy: {text}", file=sys.stderr)


def _coerce_option(raw):
    """The option number for one CLI string, else `answer.UsageError`."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise answer.UsageError(f"korapy answer needs an option number, got {raw!r}")
    if value < 1:
        raise answer.UsageError(f"korapy answer needs an option number, got {raw!r}")
    return value


def cmd_answer(args, *, tracker_factory=None) -> int:
    from korapy import reviewrecord, settings, syncli, trackers
    from korapy import tracker as iface
    from korapy.github import gh

    root = settings.find_root(os.getcwd())
    if root is None:
        _err("korapy answer needs an ops root (korapy.toml): no korapy.toml upward")
        return USAGE
    try:
        repo_part, number = answer.parse_ref(args.ref)
    except answer.UsageError as err:
        _err(str(err))
        return USAGE
    try:
        ticket_repo = reviewrecord.local_repo(repo_part, syncli.short_to_tracker(root, syncli._git))
    except ValueError as err:
        _err(f"korapy answer: {err}")
        return USAGE
    factory = tracker_factory if tracker_factory is not None else trackers.production_trackers
    # The answer write is productive, so it draws the agent class,
    # spending the reserve the loop's own reads stop at.
    mapping, problem = factory(root, [ticket_repo], git=syncli._git, priority=gh.AGENT_PRIORITY)
    if problem is not None:
        _err(f"korapy answer: {problem}")
        return USAGE
    entry = mapping.get(ticket_repo)
    if entry is None:
        _err(f"korapy answer: unknown repo {repo_part!r} (not a [[repo]] entry)")
        return USAGE
    if args.option is not None:
        try:
            option = _coerce_option(args.option)
        except answer.UsageError as err:
            _err(str(err))
            return USAGE
    else:
        option = None
    try:
        result = answer.answer(
            repo=ticket_repo,
            tracker_repo=entry.tracker_repo,
            number=number,
            option=option,
            message=args.message,
            confirm=args.confirm,
            tracker=entry.tracker,
        )
    except answer.UsageError as err:
        _err(str(err))
        return USAGE
    except answer.Refused as err:
        _err(str(err))
        return NOTHING
    except iface.TrackerError as err:
        _err(f"korapy answer: tracker unreachable: {err}")
        return UNREACHABLE
    ref = f"{entry.tracker_repo}#{number}"
    if result.already:
        print(f"already answered {ref}")
    else:
        print(f"answered {ref}")
    return OK


def build_answer_parser() -> argparse.ArgumentParser:
    """A standalone `korapy answer` parser (tests; `add_parser` below)."""
    parser = argparse.ArgumentParser(prog="korapy answer", description=__doc__)
    _add_flags(parser)
    return parser


def _add_flags(p) -> None:
    p.add_argument("ref", help="the ticket ref as REPO#N (entry name or tracker spelling)")
    p.add_argument(
        "option",
        nargs="?",
        default=None,
        help="the 1-based Options-block number to answer with",
    )
    p.add_argument(
        "-m",
        "--message",
        default=None,
        help="free-text answer, or a note beside the option",
    )
    p.add_argument(
        "--confirm",
        action="store_true",
        help="confirm answering a ticket carrying a risky label",
    )
    p.set_defaults(func=cmd_answer)


def add_parser(sub) -> None:
    """Register `answer` on the top-level subparsers."""
    p = sub.add_parser("answer", help="answer a ticket awaiting a decision")
    _add_flags(p)
