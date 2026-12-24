"""The staged-line rules over every commit of a range.

Git runs no `pre-commit` hook for `git rebase --continue`, `git am`, or a
cherry-pick or merge it concludes by itself, so those commits reach the later
gates unscanned. The `pre-push` hook and the takeoff ritual read their range
here: each commit on its own, so a line that a later commit removes is still
found. The rules are `staged`'s and the parser is `addedlines`'.

A range that cannot be read raises `gitrun.GitError`: it is never clean.
"""

import sys

from korapy import addedlines, gitrun, staged

#: The branch every range starts from: what it holds is already public. The
#: full name, because a local tag called `origin/master` wins over the short one.
BASE = "refs/remotes/origin/master"

#: What to do about a finding, for the end of a report.
HINT = (
    "a later commit does not remove the line from the branch history: rewrite the "
    "unpushed commit that adds it; when it is already pushed, tell the maintainer"
)

#: The same when only the whole branch has one: `scan` found no commit to rewrite.
NET_HINT = "the branch still holds a line that its base does not: remove the line in a new commit"


def _read(git, args, cwd, failing):
    """One git read of the real objects: a `git replace` ref would show others."""
    return gitrun.read(git, ["--no-replace-objects", *args], cwd, failing)


def _diff(git, revisions, cwd, failing):
    """The findings in the lines the diff of `revisions` adds."""
    args = [*addedlines.DIFF_ARGV, "-U0", *revisions, "--"]
    return staged.scan_diff(_read(git, args, cwd, failing))


def _added_by(sha, parents, cwd, git):
    """The findings in the lines `sha` adds that none of its parents has.

    A merge adds a line only when the diff against each parent does: a line
    from one side belongs to that side's own commit.
    """
    if not parents:
        empty = ["hash-object", "-t", "tree", "/dev/null"]
        parents = [_read(git, empty, cwd, "cannot name the empty tree").strip()]
    found = None
    for parent in parents:
        hits = _diff(git, [parent, sha], cwd, f"cannot diff commit {sha[:7]}")
        found = hits if found is None else [hit for hit in found if hit in hits]
        if not found:
            return []
    return found


def scan(tips, bases, cwd, *, git):
    """A report line per finding in the commits of `tips` that no base has, oldest first."""
    if not tips:
        return []
    revisions = [f"{tip}^{{commit}}" for tip in tips] + [f"^{base}" for base in bases]
    listed = _read(
        git,
        ["rev-list", "--reverse", "--topo-order", "--parents", *revisions, "--"],
        cwd,
        "cannot list the commits to scan",
    )
    report = []
    for row in gitrun.lines(listed):
        sha, *parents = row.split()
        report += staged.format_report(_added_by(sha, parents, cwd, git), f"commit {sha[:7]}")
    return report


def scan_net(tip, base, cwd, *, git):
    """A report line per finding in what `tip` as a whole adds to `base`.

    `scan` charges a merge with no line that a parent has, so it misses one
    that `base` removed and the merge kept: merging `tip` would bring it back.
    """
    found = _diff(git, [f"{base}...{tip}"], cwd, f"cannot diff {base}...{tip}")
    return staged.format_report(found, "branch diff")


def _pushed(text):
    """`(tips, remote tips)` from the ref lines git gives a `pre-push` hook."""
    tips, remotes = [], []
    for row in gitrun.lines(text):
        fields = row.split(" ")
        if len(fields) != 4:
            raise gitrun.GitError(f"cannot read the pushed ref line {row!r}")
        _, local, _, remote = fields
        # An all-zero id is a ref that does not exist: a delete, or a new branch.
        if local.strip("0"):
            tips.append(local)
            if remote.strip("0"):
                remotes.append(remote)
    return tips, remotes


def pre_push(refs_file, cwd=None, *, git=gitrun.run):
    """The `pre-push` gate over the saved ref lines: 0 when clean, else 1."""
    try:
        try:
            with open(refs_file, "rb") as handle:
                text = gitrun.decode(handle.read())
        except OSError as err:
            raise gitrun.GitError(f"cannot read the pushed refs: {err.strerror}") from None
        tips, bases = _pushed(text)
        lookup = ["rev-parse", "--verify", "--quiet", f"{BASE}^{{commit}}"]
        # Without the base the range is only longer, so nothing goes unscanned.
        based = gitrun.attempt(git, lookup, cwd, f"cannot resolve {BASE}").returncode == 0
        if based:
            bases.append(BASE)
        found = scan(tips, bases, cwd, git=git)
        if found and based:
            found.append(HINT)
        elif found:
            missing = f"there is no {BASE} here, so the whole history was scanned"
            found.append(f"{missing}: run git fetch origin first, then push again")
    except gitrun.GitError as err:
        found = [f"{err}; an unread range is refused (try: git fetch origin)"]
    for line in found:
        print(f"pre-push: {line}", file=sys.stderr)
    return 1 if found else 0
