"""`korapy leakcheck`: the leak guard as a verb.

Scans the commit messages in ``<base>..HEAD``, the current branch name, the
lines and the paths (new files, copies, rename targets) the branch adds since
its merge base with the base (``<base>...HEAD``), and a PR body file when
given, against the ops root's private terms.
Finding lines name the matched term, so this output stays on the ops side:
never paste it into the shared side.
"""

import argparse
import json
import os
import socket
import sys

from korapy import addedlines, diffscope, gitenv, gitrun, leakguard, projects, settings

OK, LEAK, USAGE = 0, 1, 4

#: The version stamped on every `--json` document.
SCHEMA_VERSION = 1


class CollectError(Exception):
    """The range, the branch, the diff or the body file could not be read or scanned."""


def collect(base, cwd, *, git=gitrun.run, body_file=None):
    """`(messages, branch, diff, paths, body)` for the range (all seams injected).

    `messages` is a list of ``(sha, message)`` pairs, `branch` the current
    branch name (empty when detached), `diff` the unified diff from the merge
    base, `paths` the paths that diff adds, and `body` the body file text
    (None when no file was given). With no merge base there is no diff to
    read, and git's refusal is a `CollectError`.
    """
    shown = diffscope.base_name(base)
    log = gitrun.read(
        git,
        [*gitrun.LOG, "-z", "--format=tformat:%H%x00%B", f"{base}..HEAD"],
        cwd,
        f"cannot list {shown}..HEAD",
        CollectError,
    )
    # NUL is the one character a message cannot hold, so it alone separates.
    fields = log.split("\x00")
    if fields.pop() or len(fields) % 2:
        raise CollectError(f"cannot list {shown}..HEAD: unexpected git log output")
    messages = [
        (sha, message.strip("\n")) for sha, message in zip(fields[::2], fields[1::2], strict=True)
    ]
    branch = gitrun.read(
        git, ["branch", "--show-current"], cwd, "cannot read the branch name", CollectError
    ).strip()
    # From the merge base: what the base removed since is not the branch's doing.
    span = f"{base}...HEAD"
    diff = gitrun.read(
        git, [*addedlines.DIFF_ARGV, span, "--"], cwd, f"cannot diff {shown}...HEAD", CollectError
    )
    failing = f"cannot list the paths in {shown}...HEAD"
    paths = diffscope.added_paths([span], git, cwd, failing, CollectError)
    body = None
    if body_file is not None:
        try:
            with open(body_file, encoding="utf-8", newline="") as handle:
                body = handle.read()
        except (OSError, UnicodeDecodeError) as err:
            reason = getattr(err, "strerror", None) or str(err)
            raise CollectError(f"cannot read body file {body_file}: {reason}") from None
    return messages, branch, diff, paths, body


def scan_range(messages, branch, diff, paths, body, terms):
    """Every finding in what `collect` read: the one scan of both leak gates.

    With no finding, `CollectError` when undecodable bytes or NULs could hide a term:
    the range is not proven clean. The message names no term and no path.
    """
    findings = leakguard.check_messages(messages, terms)
    if branch:
        findings.extend(leakguard.check_branch(branch, terms))
    findings.extend(leakguard.check_diff(diff, terms))
    findings.extend(leakguard.check_paths(paths, terms))
    if body is not None:
        findings.extend(leakguard.check_body(body, terms))
    if not findings and leakguard.may_hide(messages, branch, diff, paths, terms):
        raise CollectError(
            "cannot scan: undecodable bytes or NULs in the range and a private term is non-ASCII"
        )
    return findings


def _checkout_root(cwd):
    """The checkout holding `cwd`: the directory with `.git` at or above it."""
    here = os.path.realpath(cwd)
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            return os.path.realpath(cwd)
        here = parent


def _hostname():
    """The machine host name (a seam, so tests inject a fake)."""
    return socket.gethostname()


def _homedir():
    """The user's home directory (a seam, so tests inject a fake)."""
    return os.path.expanduser("~")


def find_ops_root(cwd, flag=None):
    """The ops root whose terms guard `cwd`, or None.

    `--ops` wins. Otherwise the nearest korapy.toml above the clone covers
    the inline layout, and a registered project whose repo entry's
    `clone.path` matches the checkout covers the split layout (a worktree
    resolves through its main checkout, from any subdirectory). None means
    no ops root was found and only the clone-independent built-ins apply.
    A broken registration or ops file is an error, never a silent fallback:
    a gate fails closed.
    """
    if flag is not None:
        if not os.path.isfile(settings.project_path(flag)):
            raise CollectError(f"--ops {flag} has no {settings.PROJECT_FILE}")
        return os.path.abspath(flag)
    root = settings.find_root(cwd)
    if root is not None:
        return root
    checkout = _checkout_root(cwd)
    candidates = {os.path.realpath(cwd), checkout}
    main_checkout = gitenv.worktree_main_checkout(checkout)
    if main_checkout:
        candidates.add(os.path.realpath(main_checkout))
    registered = projects.load_all()
    errors = []
    matches: list[str] = []
    for project in registered:
        try:
            covered = any(
                settings.covering_repo(project.root, candidate) is not None
                for candidate in candidates
            )
        except settings.SettingsError as err:
            errors.append(err)
            continue
        if covered and project.root not in matches:
            matches.append(project.root)
    if len(matches) > 1:
        raise CollectError(
            "this clone matches several registered ops roots, so which terms guard it is "
            f"ambiguous: {', '.join(matches)}; pass --ops DIR"
        )
    if matches:
        return matches[0]
    if errors:
        raise errors[0]
    return None


def guard_terms(ops_root):
    """The private terms guarding `ops_root`, for every gate that needs them.

    One definition shared by `leakcheck` and `takeoff`: a thin wrapper
    over `guard_terms_from_table`, so both gates guard the same terms.
    `SettingsError` propagates; each gate reports it in its own way.
    """
    if not ops_root:
        return guard_terms_from_table({}, None, project_name=settings.PROJECT_FILE)
    return guard_terms_from_table(
        settings.read_project(ops_root),
        ops_root,
        project_name=settings.project_path(ops_root),
    )


def guard_terms_from_table(table, ops_root, *, project_name):
    """The private terms guarding `ops_root`, from one pre-read table.

    The `takeoff` gate calls this with the project table its repo state
    already parsed, so the gate reads the file once; the host and home
    seams stay here, so both gates guard the same terms. `project_name`
    is required, so errors name the file the caller parsed.
    `SettingsError` propagates; each gate reports it in its own way.
    """
    return leakguard.terms_from_table(
        table,
        ops_root,
        host=_hostname(),
        home=_homedir(),
        ops_name=os.path.basename(os.path.abspath(ops_root)) if ops_root else "",
        project_name=project_name,
    )


def _as_json(findings):
    return {
        "schema_version": SCHEMA_VERSION,
        "findings": [
            {
                "where": finding.where,
                "term": finding.term.text,
                "source": finding.term.source,
                "line": finding.line,
                "column": finding.column,
                "excerpt": finding.excerpt,
            }
            for finding in findings
        ],
    }


def cmd_leakcheck(args):
    """Run the verb. Finding lines name the matched term: ops side only."""
    try:
        cwd = os.getcwd()
    except OSError as err:
        reason = err.strerror or err
        print(f"korapy leakcheck: cannot read the working directory: {reason}", file=sys.stderr)
        return USAGE
    try:
        base = diffscope.default_base(args.base, cwd=cwd, error=CollectError)
        ops_root = find_ops_root(cwd, args.ops)
    except (CollectError, settings.SettingsError) as err:
        print(f"korapy leakcheck: {err}", file=sys.stderr)
        return USAGE
    try:
        found_terms = guard_terms(ops_root)
    except settings.SettingsError as err:
        print(f"korapy leakcheck: {err}", file=sys.stderr)
        return USAGE
    try:
        findings = scan_range(*collect(base, cwd, body_file=args.body), found_terms)
    except CollectError as err:
        print(f"korapy leakcheck: {err}", file=sys.stderr)
        return USAGE
    if ops_root is None:
        print(
            "korapy leakcheck: no ops root found; only the clone-independent built-ins apply",
            file=sys.stderr,
        )
    if args.json:
        print(json.dumps(_as_json(findings), indent=2, sort_keys=True))
        return LEAK if findings else OK
    for finding in findings:
        print(f"{finding.where}: {finding.term.text} ({finding.term.source})")
        print(f"  {finding.excerpt}")
    return LEAK if findings else OK


def add_parser(sub) -> None:
    """Register `leakcheck` on the top-level subparsers."""
    from korapy.diffscope import BASE_HELP

    p = sub.add_parser(
        "leakcheck",
        help="scan messages, branch, body, added diff lines and added paths for private terms",
        description="Scan the commit messages in <base>..HEAD, the lines and "
        "the paths (new, copied and renamed files) added since the merge "
        "base with <base>, "
        "the current branch name, and a PR body file when given, against "
        "the ops root's private terms. Exit 1 names each finding; "
        "exit 4 means the range cannot be read or has no merge base, or undecodable bytes or "
        "NULs could hide a non-ASCII term. Binary files are scanned too. Finding "
        "lines name the matched term, so keep this output on the ops side: "
        "never paste it into the shared side.",
    )
    p.add_argument("--base", default=None, help=f"base ref to scan from ({BASE_HELP})")
    p.add_argument("--body", default=None, metavar="FILE", help="PR body file to scan")
    p.add_argument("--json", action="store_true", help="print the stable document")
    p.add_argument(
        "--ops",
        default=None,
        metavar="DIR",
        help="the ops root holding korapy.toml (default: discovered from the clone)",
    )
    p.set_defaults(func=cmd_leakcheck)
