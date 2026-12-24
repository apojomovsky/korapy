"""Which files a gate should look at for `<base>...HEAD`, rename-aware.

A file that only moved has no new content to lint. Listing by new name alone
makes git report a move as an addition, so every existing comment block and
function in a moved file gets charged to the change. This resolves each
change once with rename and copy detection, so a pure move drops out and a
moved file with edits carries its old path for a paired diff.

Copy detection matters when the old path survives: a move that leaves a
compatibility symlink behind never pairs as a rename, so without `-C` the
new path reads as wholly added. `--find-copies-harder` also catches a copy
whose source is untouched in the range.
"""

import os
import re

from typing import NamedTuple, Optional

from korapy import gitrun

#: The base a branch diffs against when nobody names one.
DEFAULT_BASE = "origin/master"
BASE_ENV = "BASE_REF"
#: The help text every --base flag shows.
BASE_HELP = f"default {DEFAULT_BASE} or ${BASE_ENV}"


def default_base(given=None, env=None):
    """The base ref: `given` (a --base flag), else $BASE_REF, else origin/master."""
    env = os.environ if env is None else env
    return given or env.get(BASE_ENV) or DEFAULT_BASE


# Vendored and generated paths no first-party gate lints. One pattern lives
# here so first-party gates cannot drift; each filters on is_excluded()
# and names it in its rename context.
EXCLUDED = re.compile(r"(^|/)(vendor|third_party|target|build(?:[_-][^/]*)?|\.worktrees)/")


def is_excluded(path):
    """True when a path is vendored, generated, or otherwise not linted."""
    return bool(EXCLUDED.search(path))


class DiffError(RuntimeError):
    """git could not produce the diff: a gate must fail, not pass empty."""


class Change(NamedTuple):
    path: str
    old_path: Optional[str]  # set only for a rename/copy with edits
    pure_rename: bool  # also true for a pure copy: no new content either way


def _rows(listing, failing, error):
    """`(status, paths)` per entry of a `--name-status -z` listing.

    A listing that does not pair up raises `error`: a path was cut or lost.
    """
    fields = listing.split("\0")
    whole = not fields.pop()
    rows = []
    i = 0
    while i < len(fields):
        status = fields[i]
        end = i + (3 if status[:1] in ("R", "C") else 2)
        paths = fields[i + 1 : end]
        whole = whole and bool(status) and end <= len(fields) and all(paths)
        rows.append((status, paths))
        i = end
    if not whole:
        raise error(f"{failing}: unexpected git diff output")
    return rows


def added_paths(revisions, git, cwd, failing, error):
    """Each path the diff of `revisions` adds, in git's order.

    `revisions` are the arguments that name the diff (`["main...HEAD"]`, two
    commits, `["--cached"]`). An added path is that of a new or copied file and
    the new path of a renamed one. A path the old side already has, deleted or
    changed since, is not news. NUL ends a name, so an odd one is whole; the
    options undo the user's config that would hide a path. A git that fails
    raises `error`, starting with `failing`.
    """
    args = [
        "diff",
        "--no-ext-diff",
        "--no-relative",
        "--ignore-submodules=none",
        "--no-renames",
        "-z",
        "--name-status",
        "--diff-filter=A",
        *revisions,
        "--",
    ]
    listing = gitrun.read(git, args, cwd, failing, error)
    return [path for _, paths in _rows(listing, failing, error) for path in paths]


def changes(base, git, cwd=None, pathspec=()):
    """Added, copied, modified and renamed files in base...HEAD.

    `git` is the caller's runner, so each gate keeps its own test seam.
    """
    args = [
        "diff",
        "-M",
        "-C",
        "--find-copies-harder",
        "-z",
        "--name-status",
        "--diff-filter=ACMR",
        f"{base}...HEAD",
    ]
    if pathspec:
        args += ["--", *pathspec]
    failing = f"cannot list the changes in {base}...HEAD"
    result = []
    for status, paths in _rows(gitrun.read(git, args, cwd, failing, DiffError), failing, DiffError):
        if len(paths) == 2:
            old, new = paths
            result.append(Change(new, old, status[1:] == "100"))
        else:
            result.append(Change(paths[0], None, False))
    return result


def content_changes(base, git, cwd=None, pathspec=(), context=None):
    """changes() without the files whose content did not change.

    A pure move was already linted at its old path, but only under the
    rules of that path. `context(path)` names those rules; a move into a
    different context (a .txt becoming .c, vendor/ becoming src/, tests/
    becoming src/) is charged whole, like a new file.
    """
    result = []
    for c in changes(base, git, cwd=cwd, pathspec=pathspec):
        if not c.pure_rename:
            result.append(c)
        elif context is not None and context(c.old_path) != context(c.path):
            result.append(Change(c.path, None, False))
    return result
