"""`korapy pause`: hold the dispatch loop by hand.

`pause` holds dispatch like the historic pause file; `pause --hard`
additionally stops the pass before it touches GitHub or agent state.
`pause --status` names which pause stands, since when, and why.
Clearing either pause is the bare `korapy resume` verb, owned by
`launchcli` next to the session resume (one verb, decided by whether
a ticket is named); this module only implements the pause-clearing
half as `cmd_resume`, never a pause the freeze still owns.

Exit codes: 0 held or shown, 4 usage or configuration error.
"""

import argparse
import sys
import time

OK, NO, RACE, UNREACHABLE, USAGE = 0, 1, 2, 3, 4

_STATUS_LABEL = {"hard": "hard paused", "soft": "paused", "frozen": "frozen"}


def _production_files():
    """The live pause, hard-pause and freeze files; raises PathError."""
    from korapy import drivestate, freeze

    return drivestate.pause_path(), drivestate.hard_pause_path(), freeze.freeze_path()


def cmd_pause(
    args,
    *,
    now=None,
    out=None,
    err=None,
    pause_file=None,
    hard_pause_file=None,
    freeze_file=None,
):
    """Run the `pause` verb. Seams default to the live host; tests pass fakes."""
    from korapy import freeze, pause, quotacli

    if out is None:
        out = sys.stdout
    if err is None:
        err = sys.stderr
    try:
        if pause_file is None or hard_pause_file is None or freeze_file is None:
            live = _production_files()
            if pause_file is None:
                pause_file = live[0]
            if hard_pause_file is None:
                hard_pause_file = live[1]
            if freeze_file is None:
                freeze_file = live[2]
    except Exception as problem:  # noqa: BLE001 - PathError reads as usage
        print(f"korapy pause: {problem}", file=err)
        return USAGE
    if now is None:
        now = time.time()
    if getattr(args, "status", False):
        if getattr(args, "hard", False) or getattr(args, "reason", ""):
            print("korapy pause: --status takes no --hard or --reason", file=err)
            return USAGE
        try:
            view = pause.pause_view(pause_file, hard_pause_file, freeze_file, now=now)
        except freeze.FreezeError as problem:
            print(f"korapy pause: {problem}", file=err)
            return USAGE
        except OSError as problem:
            print(f"korapy pause: cannot read the pause state: {problem}", file=err)
            return USAGE
        if view is None:
            print("not paused", file=out)
            return OK
        print(f"{_STATUS_LABEL[view['kind']]}: {view['reason']}", file=out)
        print(
            f"since: {pause.pause_iso(view['since'])} (age {quotacli.format_age(view['age_s'])})",
            file=out,
        )
        return OK
    try:
        kind = pause.write_pause(
            pause_file,
            hard_pause_file,
            hard=bool(getattr(args, "hard", False)),
            reason=getattr(args, "reason", "") or "",
        )
    except (OSError, ValueError) as problem:
        print(f"korapy pause: cannot hold the loop: {problem}", file=err)
        return USAGE
    reason = (getattr(args, "reason", "") or "").strip() or "paused by operator"
    prefix = "hard paused" if kind == "hard" else "paused"
    print(f"{prefix}: {reason}", file=out)
    return OK


def cmd_resume(
    args, *, out=None, err=None, pause_file=None, hard_pause_file=None, freeze_file=None
):
    """Run the `resume` verb. Seams default to the live host; tests pass fakes."""
    from korapy import freeze, pause

    if out is None:
        out = sys.stdout
    if err is None:
        err = sys.stderr
    try:
        if pause_file is None or hard_pause_file is None or freeze_file is None:
            live = _production_files()
            if pause_file is None:
                pause_file = live[0]
            if hard_pause_file is None:
                hard_pause_file = live[1]
            if freeze_file is None:
                freeze_file = live[2]
    except Exception as problem:  # noqa: BLE001 - PathError reads as usage
        print(f"korapy resume: {problem}", file=err)
        return USAGE
    try:
        result = pause.clear_pauses(pause_file, hard_pause_file, freeze_file)
    except freeze.FreezeError as problem:
        print(f"korapy resume: {problem}", file=err)
        print(
            "korapy resume: inspect the freeze file, then remove or repair it"
            " and run `korapy resume` again",
            file=err,
        )
        return USAGE
    except OSError as problem:
        print(f"korapy resume: cannot clear the pause: {problem}", file=err)
        return USAGE
    cleared = result["cleared"]
    if not cleared:
        if result["freeze_holds"]:
            print(
                "korapy resume: the loop is held by a freeze; run `korapy freeze end` to resume",
                file=err,
            )
        else:
            print("not paused", file=out)
        return NO
    if cleared == ["soft", "hard"]:
        what = "soft and hard pauses"
    elif cleared == ["hard"]:
        what = "hard pause"
    else:
        what = "pause"
    print(f"resumed: {what} cleared", file=out)
    if result["freeze_holds"]:
        print(
            "korapy resume: a freeze still holds the loop; run `korapy freeze end` to resume",
            file=err,
        )
    return OK


def add_parser(sub) -> None:
    """Register `pause` and `resume` on the top-level subparsers."""
    p = sub.add_parser(
        "pause",
        help="hold the dispatch loop by hand: dispatch only, or everything with --hard",
    )
    p.add_argument(
        "--hard",
        action="store_true",
        help="stop GitHub and agent activity too, not only dispatch",
    )
    p.add_argument(
        "--reason",
        default="",
        help="why the loop holds (shown on the dashboard and in doctor)",
    )
    p.add_argument(
        "--status",
        action="store_true",
        help="show which pause stands, since when, and why",
    )
    p.set_defaults(func=cmd_pause)
