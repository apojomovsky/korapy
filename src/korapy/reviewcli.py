"""`korapy review`: write and read review records.

`record` is run by the reviewer process, never the author's shell: it
states the verdict for one commit of a ticket, names the change's
author so a self-review is refused, and names the reviewer's own
session leaf (defaulting to `KORAPY_SESSION`) so the merge and
takeoff gates only honor records a drive-started reviewer session
wrote. `show` prints the record a commit
has, inherited across clean merge-ups of the PR base.

The base is authoritative, never a local ref the author's clone
controls: `show` needs `--pr`, and the base is the PR's `base_sha`
from the forge, fetched fresh. The commit under review must be the
PR's `head_sha` (`--head` pins it explicitly and must match). With no
authoritative base (no `--pr`, an unreachable forge, or a base sha
absent from the clone) the verb fails closed.

`ui-record` is run by the coordinator after the visual pass: it
records a passed UI review for one ticket and head as one `.ok`
file named for both (see `uireview`), replacing the hand-made
file the pipeline used to wait on. The head must equal the PR's
current head (a stale head is refused), and an approving review
record must cover exactly that head (the UI review waits on the
code review); both read before anything is written.

Exit codes: 0 the commit has an approving record (`approve` or
`approve-with-findings`), 1 no record, a `block`, or no authoritative
base, 3 the forge is unreachable, 4 usage (a bad verdict, a missing
author, a self-review, a commit that does not resolve, a commit
already reviewed, a bad `--forge-repo`). `ui-record` exits 0 once
the head is recorded (or already was), 1 when the head is stale or
no approving review record covers it, else the same 3 and 4. Exit 0
reports the verdict alone: the merge and takeoff gates additionally
require a proving leaf behind the record (see
`reviewrecord.proving_leaf`), so `show` passing never means the
gates will.
"""

import argparse
import json
import os
import subprocess
import sys

OK, NO, UNREACHABLE, USAGE = 0, 1, 3, 4

AGENT_ID_ENV = "KORAPY_AGENT_ID"

#: The environment entry naming the caller's own session leaf
#: (`launch` sets it on every unit): the default `--session`, so a
#: reviewer records from its own session without spelling a host path.
SESSION_ENV = "KORAPY_SESSION"


def _err(text):
    print(f"korapy: {text}", file=sys.stderr)


def _git(args, cwd):
    """A local git seam for the origin lookup. None when git cannot run."""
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


def _production_forge():
    """The live forge over the production `gh` runner.

    The call log tag is `review`, apart from the drive loop's own
    `drive`, so `gh-calls` attributes the verb's calls on their own.
    Reviews are productive calls, so they draw the agent class,
    spending the reserve the loop's own reads stop at.
    """
    from korapy.github import forge as ghforge
    from korapy.github import gh

    return ghforge.GithubForge(
        lambda args, **kwargs: gh.paced_run_with_reset_wait(
            args, caller="review", priority=gh.AGENT_PRIORITY, **kwargs
        ),
        caller="review",
        priority=gh.AGENT_PRIORITY,
    )


def _commit(raw, cwd):
    """The full SHA a reviewer named, or None when it cannot be trusted.

    A short or mistyped id would be hashed into a record file nobody ever
    looks up, so only an id git resolves here, or a full SHA from a
    reviewer outside the reviewed checkout, is taken.
    """
    from korapy import merge, mergeup

    raw = str(raw or "").strip()
    resolved = mergeup.resolve_commit(raw, cwd)
    if resolved:
        return resolved
    if merge.FULL_SHA.fullmatch(raw):
        return raw.lower()
    return None


def _session_repo(verb, repo):
    """`repo` through the one short-name resolver, or None with a loud line.

    The ticket positionals take the short `[[repo]]` entry name or the
    store's tracker repo; records live under the short name either
    way. An unresolvable repository names its key on stderr.
    """
    from korapy import reviewrecord, settings, syncli

    try:
        resolved = reviewrecord.local_repo(
            repo, syncli.short_to_tracker(settings.find_root(os.getcwd()), _git)
        )
    except ValueError as err:
        _err(f"review {verb}: {err}")
        return None
    return resolved


def _parse_finding(raw, verdict):
    """One `severity:text` finding entry, optionally with the verdict. Pure.

    The one parser behind `--finding` and `--unfixable-finding`, so
    the two flags never drift apart: a missing colon reads as a note
    with the whole text, like the record gate grades it.
    """
    severity, sep, text = str(raw).partition(":")
    if not sep:
        severity, text = "", severity
    entry = {"severity": severity.strip() or "note", "text": text.strip()}
    if verdict:
        entry["verdict"] = verdict
    return entry


def cmd_record(args: argparse.Namespace) -> int:
    from korapy import reviewrecord

    repo = _session_repo("record", args.repo)
    if repo is None:
        return USAGE
    reviewer = args.reviewer or os.environ.get(AGENT_ID_ENV, "")
    if not reviewer:
        _err(f"review record needs --reviewer (or {AGENT_ID_ENV})")
        return USAGE
    session = args.session or os.environ.get(SESSION_ENV, "")
    commit = _commit(args.commit, os.getcwd())
    if commit is None:
        _err(
            f"review record refused: --commit {args.commit!r} does not resolve to one "
            "commit here; pass the full sha (git rev-parse HEAD) or run from the "
            "reviewed checkout"
        )
        return USAGE
    findings = [_parse_finding(raw, None) for raw in args.finding]
    findings.extend(
        _parse_finding(raw, reviewrecord.UNFIXABLE)
        for raw in getattr(args, "unfixable_finding", None) or ()
    )
    try:
        path = reviewrecord.write_record(
            repo,
            args.number,
            commit,
            reviewer=reviewer,
            verdict=args.verdict,
            findings=findings,
            question=args.question,
            session=session,
            author=args.author,
        )
    except ValueError as err:
        _err(f"review record refused: {err}")
        return USAGE
    print(path)
    return OK


def cmd_show(args: argparse.Namespace, forge=None) -> int:
    from korapy import forge as iface, mergeup, reviewrecord
    from korapy.github import forge as ghforge

    if args.pr is None:
        _err("review show needs --pr N: the base is the PR's base_sha from the forge")
        return NO
    repo = _session_repo("show", args.repo)
    if repo is None:
        return USAGE
    forge_repo = args.forge_repo or ghforge.origin_repo(os.getcwd(), _git)
    if forge_repo is None:
        _err("review show needs --forge-repo owner/name: no forge repo in the origin remote")
        return NO
    if not ghforge.is_repo_name(forge_repo):
        _err(f"review show needs --forge-repo as owner/name, got {forge_repo!r}")
        return USAGE
    adapter = forge if forge is not None else _production_forge()
    try:
        pr = adapter.pull_request(forge_repo, args.pr)
    except iface.ForgeError as err:
        _err(f"review show: forge unreachable: {err}")
        return UNREACHABLE
    cwd = os.getcwd()
    commit = _commit(args.commit, cwd)
    if commit is None:
        _err(f"--commit {args.commit!r} does not resolve to one commit here")
        return USAGE
    if args.head is not None and args.head != pr.head_sha:
        _err(f"--head {args.head} is not the head {pr.head_sha} of {forge_repo}#{args.pr}")
        return NO
    want = args.head or pr.head_sha
    if commit != want:
        _err(f"commit {commit} is not the head {want} of {forge_repo}#{args.pr}")
        return NO
    if mergeup.resolve_commit(pr.base_sha, cwd) is None:
        _err(f"PR base {pr.base_sha} is not present in this clone")
        return NO
    record, found = mergeup.find_record(
        lambda c: reviewrecord.read_record(repo, args.number, c),
        commit,
        pr.base_sha,
        cwd,
    )
    if record is None:
        _err(f"no review record for {repo} {args.number} commit {reviewrecord.commit_id(commit)}")
        return NO
    if args.json:
        print(
            json.dumps(
                dict(record, inherited_from=found if found != commit else None), sort_keys=True
            )
        )
        return OK if reviewrecord.approves(record) else NO
    inherited = (
        ""
        if found == commit
        else f" (inherited from {reviewrecord.commit_id(found)} across a clean merge-up)"
    )
    print(f"{record['verdict']} by {record['reviewer']} on {record['commit']}{inherited}")
    for finding in record.get("findings") or []:
        marker = " [unfixable]" if reviewrecord.is_unfixable(finding) else ""
        print(f"- {finding.get('severity', 'note')}{marker}: {finding.get('text', '')}")
    return OK if reviewrecord.approves(record) else NO


def cmd_ui_record(args: argparse.Namespace, forge=None) -> int:
    from korapy import forge as iface, uireview

    repo = _session_repo("ui-record", args.repo)
    if repo is None:
        return USAGE
    forge_repo = args.forge_repo or _origin_forge_repo()
    if forge_repo is None:
        _err("review ui-record needs --forge-repo owner/name: no forge repo in the origin remote")
        return NO
    from korapy.github import forge as ghforge

    if not ghforge.is_repo_name(forge_repo):
        _err(f"review ui-record needs --forge-repo as owner/name, got {forge_repo!r}")
        return USAGE
    adapter = forge if forge is not None else _production_forge()
    try:
        pr = adapter.pull_request(forge_repo, args.pr)
    except iface.ForgeError as err:
        _err(f"review ui-record: forge unreachable: {err}")
        return UNREACHABLE
    commit = _commit(args.head, os.getcwd())
    if commit is None:
        _err(
            f"review ui-record refused: --head {args.head!r} does not resolve to one "
            "commit here; pass the full sha (git rev-parse HEAD)"
        )
        return USAGE
    if commit != str(getattr(pr, "head_sha", "") or "").strip().lower():
        _err(
            f"review ui-record refused: --head {commit} is not the current head "
            f"{getattr(pr, 'head_sha', '')} of {forge_repo}#{args.pr}"
        )
        return NO
    from korapy import reviewrecord

    record = reviewrecord.read_record(repo, args.number, commit)
    if record is None or not reviewrecord.approves(record):
        _err(
            f"review ui-record refused: no approving review record for {repo} {args.number} "
            f"commit {reviewrecord.commit_id(commit)} (the UI review waits on the code review)"
        )
        return NO
    try:
        path = uireview.write_record(repo, args.number, commit)
    except ValueError as err:
        _err(f"review ui-record refused: {err}")
        return USAGE
    print(path)
    return OK


def _origin_forge_repo():
    """The clone's origin remote as `owner/name`, or None."""
    from korapy.github import forge as ghforge

    return ghforge.origin_repo(os.getcwd(), _git)


def ticket_parser() -> argparse.ArgumentParser:
    """The shared ticket positionals: `REPO NUMBER`.

    One parser for every verb that takes the ticket explicitly (`review`
    and `merge`), so the two spell the ticket the same way. No second
    copy: `merge` reuses this one.
    """
    ticket = argparse.ArgumentParser(add_help=False)
    ticket.add_argument("repo", help="the ticket's repository name")
    ticket.add_argument("number", type=int, help="the ticket number")
    return ticket


def add_parser(sub) -> None:
    """Register `review` and its verbs on the top-level subparsers."""
    from korapy import reviewrecord

    ticket = ticket_parser()
    review = sub.add_parser("review", help="review records: proof a separate reviewer looked")
    verbs = review.add_subparsers(dest="review_verb", required=True)
    p = verbs.add_parser("record", parents=[ticket], help="state a verdict on one commit")
    p.add_argument(
        "--commit", required=True, help="the reviewed commit (a full sha, or a ref here)"
    )
    p.add_argument("--verdict", required=True, choices=reviewrecord.VERDICTS, help="the verdict")
    p.add_argument("--finding", action="append", default=[], help="severity:text (repeatable)")
    p.add_argument(
        "--unfixable-finding",
        action="append",
        default=[],
        help="severity:text the worker cannot fix, filed as a follow-up (repeatable)",
    )
    p.add_argument("--reviewer", default=None, help=f"the reviewer's agent id (or {AGENT_ID_ENV})")
    p.add_argument(
        "--author", required=True, help="the change's author; refused as its own reviewer"
    )
    p.add_argument("--question", default="", help="the one question the review answered")
    p.add_argument(
        "--session",
        default="",
        help=f"the reviewer's own session leaf (or {SESSION_ENV}, set on every unit)",
    )
    p.set_defaults(func=cmd_record)
    p = verbs.add_parser("show", parents=[ticket], help="the record a commit has, or inherits")
    p.add_argument(
        "--commit", default="HEAD", help="the commit (default HEAD, must be the PR head)"
    )
    p.add_argument(
        "--pr",
        type=int,
        default=None,
        help="the PR number: the base is the PR's base_sha from the forge (required)",
    )
    p.add_argument(
        "--forge-repo",
        default=None,
        help="owner/name for the forge lookup (default: the clone's origin remote)",
    )
    p.add_argument(
        "--head",
        default=None,
        help="pin the expected PR head sha (must equal the forge head)",
    )
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_show)
    p = verbs.add_parser(
        "ui-record", parents=[ticket], help="record a passed UI review for one head"
    )
    p.add_argument(
        "--pr",
        type=int,
        required=True,
        help="the PR number: the recorded head must equal its head_sha from the forge",
    )
    p.add_argument("--head", required=True, help="the reviewed head sha (must equal the PR head)")
    p.add_argument(
        "--forge-repo",
        default=None,
        help="owner/name for the forge lookup (default: the clone's origin remote)",
    )
    p.set_defaults(func=cmd_ui_record)
