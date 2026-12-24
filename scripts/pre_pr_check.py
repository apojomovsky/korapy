#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Takeoff ritual before a PR: `make pre-pr-check PR_BODY=<file> [TEST=1]`.

Blocking checks (exit 1, with a fix line each):
  - the tree is a worktree under `.worktrees/`, on a `<type>/<n>-<slug>` branch
  - the tree is clean, and not behind `origin/master`
  - every commit since `origin/master` passes the commit-msg rules
  - no commit since `origin/master` adds a line the pre-commit scan refuses
    (em-dash, conflict marker, personal data, bare ignore) or a path that holds
    personal data, and neither does the branch as a whole, so a merge brings
    back nothing that master removed
  - the PR body has real newlines, links the branch's ticket with
    `Closes #N` or `Refs #N`, and has a non-empty `## Review` section
  - with --test, the suite passes, or a fresh matrix stamp proves
  the same tree so the suite is not run again

Exit 4 on a usage error (no body file) or a git read that fails.

Exit 75 when the test lane is busy: retry to reuse the running suite's proof.
"""

import argparse
import importlib.machinery
import importlib.util
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
from korapy import checkstamp, gitrun, lane, rangescan, shipgate

# korapy's own takeoff gates against its own master, whatever base a
# caller's $BASE_REF names for the diff tools: a PR here always targets it.
BASE = rangescan.BASE
BASE_NAME = BASE.removeprefix("refs/remotes/")
BRANCH_RE = re.compile(r"^[a-z]+/(\d+)-[\w.-]+$")
LINK_RE = re.compile(r"\b(?:closes|fixes|resolves|refs)\s+#(\d+)\b", re.IGNORECASE)
CODE_RE = re.compile(r"```.*?```|`[^`\n]*`", re.DOTALL)
REVIEW_RE = re.compile(r"^## Review[ \t]*\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
EM_DASH = "—"


def git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def commit_rules():
    """The commit-msg hook as a module, so takeoff and the hook share one rule."""
    path = os.path.join(ROOT, ".githooks", "commit-msg")
    loader = importlib.machinery.SourceFileLoader("commit_msg_hook", path)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def check_tree(cwd):
    found = []
    top = git(["rev-parse", "--show-toplevel"], cwd).stdout.strip()
    if f"{os.sep}.worktrees{os.sep}" not in top + os.sep:
        found.append(
            f"{top} is not a worktree under .worktrees/: "
            "git worktree add .worktrees/<n>-<slug> -b <type>/<n>-<slug> origin/master"
        )
    branch = git(["rev-parse", "--abbrev-ref", "HEAD"], cwd).stdout.strip()
    if not BRANCH_RE.match(branch):
        found.append(f"branch {branch!r} is not <type>/<issue>-<slug>")
    if git(["status", "--porcelain"], cwd).stdout.strip():
        found.append("uncommitted changes: commit or stash them")
    if git(["rev-parse", "--verify", "--quiet", BASE], cwd).returncode != 0:
        found.append(f"{BASE_NAME} does not resolve: git fetch origin")
        return found, branch
    behind = git(["rev-list", "--count", f"HEAD..{BASE}"], cwd).stdout.strip()
    if behind not in ("", "0"):
        found.append(f"{behind} commit(s) behind {BASE_NAME}: git merge {BASE_NAME}")
    return found, branch


def check_commits(cwd, rules):
    found = []
    listing = ["log", "--format=%H%x00%B%x01", f"{BASE}..HEAD"]
    log = gitrun.read(gitrun.run, listing, cwd, f"cannot list {BASE}..HEAD")
    for entry in filter(str.strip, log.split("\x01")):
        sha, _, message = entry.strip().partition("\x00")
        merge = len(git(["rev-list", "--parents", "-n1", sha], cwd).stdout.split()) > 2
        for problem in rules.problems(message, merge):
            found.append(f"commit {sha[:7]}: {problem}")
    commits = rangescan.scan(["HEAD"], [BASE], cwd, git=gitrun.run)
    net = rangescan.scan_net("HEAD", BASE, cwd, git=gitrun.run)
    found += commits + net
    if commits:
        found.append(rangescan.HINT)
    elif net:
        found.append(rangescan.NET_HINT)
    return found


def check_body(text, branch):
    found = []
    prose = CODE_RE.sub("", text)
    if "\\n" in prose or "\\r" in prose:
        found.append("literal \\n in the PR body: write it to a file with real newlines")
    match = BRANCH_RE.match(branch or "")
    linked = {int(n) for n in LINK_RE.findall(prose)}
    if match and int(match.group(1)) not in linked:
        found.append(
            f"the body does not link #{match.group(1)}: start it with "
            f"`Closes #{match.group(1)}` (or `Refs` for a partial win)"
        )
    review = REVIEW_RE.search(text)
    if not review or not review.group(1).strip():
        found.append("no `## Review` section, or it is empty (AGENTS.md, review gate)")
    if EM_DASH in text:
        found.append("em-dash in the PR body")
    return found


def tree_hash(cwd):
    proc = git(["rev-parse", "HEAD^{tree}"], cwd)
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


# The suite command, kept in step with the Makefile's UNITTEST definition
# (`UNITTEST = python -m unittest discover -t . -s tests`; the matrix legs
# wrap it with `--isolated --python <v>`, `make test` with `-v`). The
# agreement test in tests/test_checkstamp.py fails when the two drift apart.
SUITE_ARGV = ("python", "-m", "unittest", "discover", "-t", ".", "-s", "tests")

#: The test-lane wrap a lane run puts around every suite run when the
#: lane switch opts in: one of the lane's slots, released on exit, so
#: concurrent agents share the host instead of running the suite on
#: top of each other. Without the switch the suite runs at once. The
#: agreement test in tests/test_pre_pr_check.py fails when this drifts
#: from the Makefile's conditional `LANE_TESTS`.
LANE_ARGV = ("korapy", "lane", "run", "--name", "tests", "--")


def _ship_identity(cwd):
    """`(branch, ticket)` for the ship record, best effort.

    The branch names the ticket (`<type>/<n>-<slug>`); anything
    unreadable reads `("unknown", None)`, so identity never fails the
    gate: the rerun still runs, only the record goes generic.
    """
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    if proc.returncode != 0:
        return "unknown", None
    branch = (proc.stdout or "").strip()
    match = BRANCH_RE.match(branch or "")
    if match is None:
        return branch or "unknown", None
    return branch, int(match.group(1))


def _replay(proc):
    """Print a captured suite run's output back to its own streams."""
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="", file=sys.stderr)


def _record_give_up(cwd, failed, output, env):
    """Record a gave-up ship with its failed tests and log path.

    Best effort and silent: the record pages the loop through
    snapshot attention, but a torn state dir never changes the
    verdict the caller already computed.
    """
    try:
        branch, ticket = _ship_identity(cwd)
        if branch == "unknown":
            return
        log = shipgate.save_log(branch, output, env=env)
        shipgate.record(branch, ticket, failed, log, env=env)
    except (OSError, ValueError):
        pass


def _clear_give_up(cwd, env):
    """Forget a branch's give-up once its ship goes green.

    Best effort and silent, like the record path: a torn state dir
    never fails a green gate.
    """
    try:
        branch, _ = _ship_identity(cwd)
        shipgate.clear(branch, env=env)
    except (OSError, ValueError):
        pass


def run_suite(cwd, env=None):
    """Run the suite, through the test lane only when the switch opts in.

    Only a run with `LANE=1` (or `KORAPY_LANE=1` in the environment)
    queues: a person's run builds now instead of waiting behind agent
    suites. A failed run reruns only the failed tests once (through
    the same lane wrap) before counting the failure, and records
    which tests failed; a rerun that still fails records the give-up
    with the failed tests and the log path for snapshot attention.
    A green run clears the branch's give-up record. Tests fake the
    seam.
    """
    resolved = env if env is not None else os.environ
    if lane.use_lane(resolved):
        prefix = ["uv", "run", "--locked", *LANE_ARGV, "uv", "run", "--locked"]
    else:
        prefix = ["uv", "run", "--locked"]
    argv = [*prefix, *SUITE_ARGV]
    proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if proc.returncode == 75:
        _replay(proc)
        return proc.returncode
    if proc.returncode == 0:
        _replay(proc)
        _clear_give_up(cwd, env if env is not None else os.environ)
        return 0
    failed = shipgate.parse_failed_ids((proc.stdout or "") + (proc.stderr or ""))
    if not failed or not shipgate.rerun_enabled():
        _replay(proc)
        return proc.returncode
    print(f"pre-pr-check: rerunning {len(failed)} failed test(s): {' '.join(failed)}")
    rerun = subprocess.run(
        [*prefix, *shipgate.rerun_argv(failed)], cwd=cwd, capture_output=True, text=True
    )
    _replay(rerun)
    if rerun.returncode == 75:
        return rerun.returncode
    if rerun.returncode == 0:
        print("pre-pr-check: failed tests passed on rerun, counting the ship as green")
        _clear_give_up(cwd, env if env is not None else os.environ)
        return 0
    output = (rerun.stdout or "") + (rerun.stderr or "")
    _record_give_up(cwd, failed, output, env if env is not None else os.environ)
    print(
        f"pre-pr-check: ship gave up after rerun: {' '.join(failed)}",
        file=sys.stderr,
    )
    return rerun.returncode


def suite_proof_with(text, tree, pythons, now):
    """`(True, detail)` when `text` proves `tree` on at least `pythons`.

    Pure: the stamp text, the tree and the clock all arrive as arguments,
    so tests pin them. One proof per tree: a stamp for a superset of the
    needed interpreters reuses, so the pinned local run, the matrix, the
    takeoff and the gate all share the same file. Every False carries
    the miss reason; the caller runs the suite again.
    """
    if checkstamp.stamp_covers(text, tree, pythons, now):
        return True, "the green proof already passed for this tree"
    verdict = checkstamp.stamp_status(text, tree, pythons, now)
    reasons = {
        "missing": "no check stamp",
        "corrupt": "the check stamp is corrupt",
        "different-tree": "the check stamp is for another tree",
        "different-pythons": "the check stamp covers other interpreters",
        "stale": "the check stamp is stale",
    }
    return False, reasons.get(verdict, "no usable check stamp")


def suite_proof(cwd, pythons):
    """`(True, detail)` when a fresh proof for this tree covers `pythons`."""
    tree = tree_hash(cwd)
    return suite_proof_with(checkstamp.read_stamp(tree), tree, pythons, time.time())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--body", required=True, help="the PR body file")
    parser.add_argument("--test", action="store_true", help="also run the suite")
    parser.add_argument(
        "--pythons",
        default=None,
        help="interpreters a reused stamp must cover, e.g. '3.11 3.14'",
    )
    parser.add_argument("--cwd", default=os.getcwd())
    args = parser.parse_args(argv)
    try:
        with open(args.body, encoding="utf-8") as handle:
            body = handle.read()
    except OSError as err:
        print(
            f"pre-pr-check: cannot read the PR body ({err}); pass PR_BODY=<file>", file=sys.stderr
        )
        return 4
    found, branch = check_tree(args.cwd)
    try:
        found += check_commits(args.cwd, commit_rules())
    except gitrun.GitError as err:
        if not found:
            print(f"pre-pr-check: {err}", file=sys.stderr)
            return 4
        found.append(str(err))
    found += check_body(body, branch)
    if args.test and not found:
        reused, detail = suite_proof(args.cwd, args.pythons)
        if reused:
            print(f"pre-pr-check: reusing the green proof ({detail}), skipping the suite")
        else:
            code = run_suite(args.cwd)
            if code == 75:
                print(
                    "pre-pr-check: test lane busy, retry to reuse the running suite's proof",
                    file=sys.stderr,
                )
                return 75
            elif code != 0:
                found.append("the test suite failed (make test)")
    for problem in found:
        print(f"pre-pr-check: {problem}", file=sys.stderr)
    if not found:
        print("pre-pr-check: ok")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
