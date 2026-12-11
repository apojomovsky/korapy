#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Cut a release: `make release VERSION=X.Y.Z [DRY=1]`.

Refuses (exit 1, one reason per line) unless the tree is releasable:
on the default branch, clean, freshly fetched and in sync with the
remote, the version greater than the last tag, the tag not taken yet,
CHANGELOG.md carrying a section for the version with a curated
Highlights paragraph, and a fresh green-matrix proof for this tree
(`make check MATRIX=1` stamps one). Then it bumps the `pyproject.toml`
version,
re-locks with `uv lock`, commits both files as `chore(release): vX.Y.Z`,
creates the annotated tag `vX.Y.Z`, and prints the one command that
pushes both. `--dry-run` prints everything it would do and changes
nothing.

`--notes VERSION` prints the changelog section for the version (the
release workflow uses it for the GitHub release notes).

Exit codes follow the repo rule: 0 done, 1 a gate said no (or a release
step failed), 2 the tag race was lost, 3 the remote cannot be read,
4 usage.
"""

import argparse
import dataclasses
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
from korapy import checkstamp, gitenv, version as version_mod

DEFAULT_BRANCH = "master"
REMOTE = "origin"
CHANGELOG_NAME = "CHANGELOG.md"
PYPROJECT_NAME = "pyproject.toml"
UV_LOCK_NAME = "uv.lock"

#: A version section starts here; the next `## [` line (or EOF) ends it.
SECTION_RE = re.compile(r"^## \[(?P<version>[^\]]+)\].*$", re.MULTILINE)

#: The generated-file placeholder: present means Highlights is uncurated.
HIGHLIGHTS_PLACEHOLDER_RE = re.compile(r"no highlights recorded yet", re.IGNORECASE)


class UsageError(Exception):
    """A usage error: exit 4, not a gate refusal."""


def parse_requested(text):
    """The `(major, minor, patch)` triple for `X.Y.Z`, else UsageError."""
    raw = (text or "").strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", raw):
        raise UsageError(f"VERSION must be X.Y.Z, got {text!r}")
    parsed = version_mod.parse_version(f'[project]\nversion = "{raw}"\n')
    if parsed is None:
        raise UsageError(f"VERSION must be X.Y.Z, got {text!r}")
    return parsed


def tag_name(triple):
    """`vX.Y.Z` for a version triple."""
    return "v" + version_mod.format_version(triple)


def last_tag_version(tags):
    """The greatest `vX.Y.Z` triple in `tags`, or None when there is none."""
    found = []
    for tag in tags or ():
        if not isinstance(tag, str) or not tag.startswith("v"):
            continue
        parsed = version_mod.parse_version(f'[project]\nversion = "{tag[1:]}"\n')
        if parsed is not None:
            found.append(parsed)
    return max(found) if found else None


def find_section(text, triple):
    """The `## [X.Y.Z]` section body, or None when the file has no such section.

    Pure: `text` is the changelog content. The match is exact on the
    bracketed version; `## [Unreleased]` never counts.
    """
    wanted = version_mod.format_version(triple)
    matches = list(SECTION_RE.finditer(text or ""))
    for index, match in enumerate(matches):
        if match.group("version").strip() == wanted:
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text or "")
            return (text or "")[match.end() : end]
    return None


def highlights_ok(section):
    """Whether `section` carries a curated Highlights paragraph.

    Pure: the `### Highlights` block must hold prose beyond the
    generated-file placeholder. A missing Highlights heading refuses.
    """
    heading = re.search(r"^### Highlights[ \t]*$", section or "", re.MULTILINE)
    if heading is None:
        return False
    rest = (section or "")[heading.end() :]
    stop = re.search(r"^(?:## |### |<!--)", rest, re.MULTILINE)
    body = rest[: stop.start()] if stop else rest
    body = body.strip()
    if not body:
        return False
    return HIGHLIGHTS_PLACEHOLDER_RE.search(body) is None


def extract_notes(text, triple):
    """The changelog section for `triple` minus its `## [X.Y.Z]` title line.

    Pure: the release notes for the GitHub release. None when the file
    has no such section.
    """
    section = find_section(text, triple)
    if section is None:
        return None
    return section.strip() + "\n"


#: The version line, split around the number so a bump keeps the file's
#: own spacing, quotes and newline exactly.
BUMP_PATTERN = re.compile(r'^(version\s*=\s*")[^"]*(")', re.MULTILINE)


def bump_pyproject(text, triple):
    """`text` with the `[project]` `version = ` line set to `triple`, or None.

    Pure: replaces the version literal inside the `[project]` section
    only (through the same helper the read uses), so a version pin in
    any other section is never touched. None when the file holds no
    `[project]` version line, so the caller refuses instead of writing.
    """
    wanted = version_mod.format_version(triple)
    span = version_mod.project_span(text)
    if span is None:
        return None
    start, end = span
    head, body, tail = (text or "")[:start], (text or "")[start:end], (text or "")[end:]
    updated, count = BUMP_PATTERN.subn(rf"\g<1>{wanted}\g<2>", body, count=1)
    if count != 1:
        return None
    return head + updated + tail


@dataclasses.dataclass(frozen=True)
class ReleaseFacts:
    """Everything the release decision reads, gathered at the seams."""

    branch: str
    clean: bool
    head: str
    tree: str
    behind: int | None
    ahead: int | None
    tags: tuple | None
    changelog: str | None
    stamp_text: str
    now: float
    branch_ok: bool = True
    status_ok: bool = True
    fetch_ok: bool = True


@dataclasses.dataclass(frozen=True)
class WriteVersion:
    path: str
    text: str


@dataclasses.dataclass(frozen=True)
class UvLock:
    """Re-lock after the version bump, so the tagged tree stays fresh."""

    command: str = "uv lock"


@dataclasses.dataclass(frozen=True)
class GitCommit:
    message: str


@dataclasses.dataclass(frozen=True)
class GitTag:
    name: str
    message: str


@dataclasses.dataclass(frozen=True)
class PrintPush:
    command: str


def push_command(tag):
    """The one command that pushes the release commit and the tag."""
    return f"git push {REMOTE} {DEFAULT_BRANCH} {tag}"


def decide(facts, requested):
    """The gate refusals for `requested`, [] when releasable. Pure."""
    found = []
    if not facts.branch_ok:
        found.append("git rev-parse failed: git could not read the current branch")
        return found
    if facts.branch != DEFAULT_BRANCH:
        found.append(
            f"on branch {facts.branch!r}, release from {DEFAULT_BRANCH}: "
            f"git checkout {DEFAULT_BRANCH}"
        )
        return found
    if not facts.status_ok:
        found.append("git status failed: git could not read the tree state")
        return found
    if not facts.clean:
        found.append("uncommitted changes: commit or stash them")
        return found
    if not facts.fetch_ok:
        found.append(f"git fetch {REMOTE} failed: the remote state is unknown")
        return found
    if facts.behind is None:
        found.append(f"{REMOTE}/{DEFAULT_BRANCH} does not resolve: git fetch {REMOTE}")
        return found
    if facts.behind > 0:
        found.append(
            f"{facts.behind} commit(s) behind {REMOTE}/{DEFAULT_BRANCH}: "
            f"git merge {REMOTE}/{DEFAULT_BRANCH}"
        )
        return found
    if facts.ahead is None:
        found.append(f"push state with {REMOTE}/{DEFAULT_BRANCH} is unknown: git fetch {REMOTE}")
        return found
    if facts.ahead > 0:
        found.append(f"{facts.ahead} commit(s) ahead of {REMOTE}/{DEFAULT_BRANCH}: push first")
        return found
    if facts.tags is None:
        found.append("could not list tags: git tag --list failed")
        return found
    tag = tag_name(requested)
    if tag in facts.tags:
        found.append(f"tag {tag} already exists")
        return found
    last = last_tag_version(facts.tags)
    if last is not None and requested <= last:
        found.append(
            f"version {version_mod.format_version(requested)} is not greater than "
            f"the last tag {tag_name(last)}"
        )
        return found
    if facts.changelog is None:
        found.append(f"no {CHANGELOG_NAME}: the release needs its notes file")
        return found
    wanted = version_mod.format_version(requested)
    section = find_section(facts.changelog, requested)
    if section is None:
        found.append(
            f'no [{wanted}] section in {CHANGELOG_NAME}: add a "## [{wanted}]" '
            "section with a Highlights paragraph"
        )
        return found
    if not highlights_ok(section):
        found.append(
            f"the [{wanted}] Highlights paragraph in {CHANGELOG_NAME} is missing or uncurated"
        )
        return found
    verdict = checkstamp.stamp_status(
        facts.stamp_text, facts.tree, checkstamp.MATRIX_PYTHONS, facts.now
    )
    if verdict != "fresh":
        reasons = {
            "missing": "no check stamp: run make check on this tree",
            "corrupt": "the check stamp is corrupt: run make check on this tree",
            "different-tree": "the check stamp is for another tree: run make check",
            "different-pythons": "the check stamp covers other interpreters: run make check MATRIX=1",
            "stale": "the check stamp is stale: run make check",
        }
        found.append(reasons.get(verdict, "no usable check stamp: run make check"))
    return found


def refusal_code(facts, problems):
    """The exit code for gate refusals: 3 or 1. Pure.

    3 when the refusal means the remote state is unknown (the fetch
    failed, or a behind/ahead count cannot be read), so automation can
    tell an unreachable host from a tree that needs attention; 1 for
    every other gate. Earlier gates (branch, status, dirt) are checked
    first, so a wrong-branch or dirty tree still exits 1 even when the
    remote was never contacted.
    """
    if (
        problems
        and facts.branch_ok
        and facts.branch == DEFAULT_BRANCH
        and facts.status_ok
        and facts.clean
        and (not facts.fetch_ok or facts.behind is None or facts.ahead is None)
    ):
        return 3
    return 1


def plan(facts, requested):
    """`(problems, actions)`: refusals, or the steps a release takes. Pure."""
    problems = decide(facts, requested)
    if problems:
        return problems, []
    tag = tag_name(requested)
    message = f"chore(release): {tag}"
    actions = [
        WriteVersion(path=PYPROJECT_NAME, text=""),
        UvLock(),
        GitCommit(message=message),
        GitTag(name=tag, message=tag),
        PrintPush(command=push_command(tag)),
    ]
    return [], actions


def default_git(args, cwd):
    """The git seam: `(returncode, stdout)` for `git args` in `cwd`."""
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=gitenv.clean_env(),
    )
    return proc.returncode, proc.stdout


def default_run(args, cwd):
    """The run seam: `(returncode, stdout)` for `args` in `cwd`.

    Today the only step through it is `uv lock` after the version bump;
    it stays generic so later release steps reuse the same fake.
    """
    proc = subprocess.run(
        list(args),
        cwd=cwd,
        capture_output=True,
        text=True,
        env=gitenv.clean_env(),
    )
    return proc.returncode, proc.stdout


def read_file(path):
    """The file text; raises OSError when missing."""
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def write_file(path, text):
    """Write `text` to `path`."""
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


@dataclasses.dataclass
class Seams:
    """The injectable edges: git, subprocess runs, files, stamp and clock."""

    git: Callable | None = None
    run: Callable | None = None
    read: Callable | None = None
    write: Callable | None = None
    now: Callable | None = None
    stamp: Callable | None = None

    def __post_init__(self):
        if self.git is None:
            self.git = default_git
        if self.run is None:
            self.run = default_run
        if self.read is None:
            self.read = read_file
        if self.write is None:
            self.write = write_file
        if self.now is None:
            self.now = time.time
        if self.stamp is None:
            self.stamp = checkstamp.read_stamp

    def run_git(self, args, cwd):
        git = self.git
        assert git is not None
        return git(args, cwd)

    def run_cmd(self, args, cwd):
        run = self.run
        assert run is not None
        return run(args, cwd)

    def read_path(self, path):
        read = self.read
        assert read is not None
        return read(path)

    def write_path(self, path, text):
        write = self.write
        assert write is not None
        write(path, text)

    def now_s(self):
        now = self.now
        assert now is not None
        return now()

    def stamp_text(self, tree):
        stamp = self.stamp
        assert stamp is not None
        return stamp(tree)


def _lines(seams, args, cwd):
    code, out = seams.run_git(args, cwd)
    if code != 0:
        return None
    return out


def collect(cwd, seams):
    """Gather the release facts in `cwd`. The only impure step.

    The remote state is read fresh: `git fetch` runs before the
    behind/ahead counts, so a stale tracking ref never passes the
    in-sync gate. A failed fetch (or failed counts) leaves the counts
    unknown and the gate refuses.
    """
    code, out = seams.run_git(("rev-parse", "--abbrev-ref", "HEAD"), cwd)
    branch_ok = code == 0
    branch = out.strip() if branch_ok else ""
    code, out = seams.run_git(("status", "--porcelain"), cwd)
    status_ok = code == 0
    clean = status_ok and not out.strip()
    code, out = seams.run_git(("rev-parse", "HEAD"), cwd)
    head = out.strip() if code == 0 else ""
    code, out = seams.run_git(("rev-parse", "HEAD^{tree}"), cwd)
    tree = out.strip() if code == 0 else ""
    # No network before the local gates pass: a wrong branch, an
    # unreadable status or a dirty tree is refused without contacting
    # the remote, so even a dry run changes nothing and fetches nothing
    # until the tree is worth checking. The counts stay unknown, which
    # the gate refuses; `decide` reports the earlier gate first.
    fetch_ok = False
    behind = ahead = None
    if branch_ok and branch == DEFAULT_BRANCH and status_ok and clean:
        fetch_code, _ = seams.run_git(("fetch", REMOTE), cwd)
        fetch_ok = fetch_code == 0
    if fetch_ok:
        raw = _lines(seams, ("rev-list", "--count", f"HEAD..{REMOTE}/{DEFAULT_BRANCH}"), cwd)
        if raw is not None:
            try:
                behind = int(raw.strip())
                raw_ahead = _lines(
                    seams, ("rev-list", "--count", f"{REMOTE}/{DEFAULT_BRANCH}..HEAD"), cwd
                )
                ahead = int(raw_ahead.strip()) if raw_ahead is not None else None
            except ValueError:
                behind = ahead = None
    code, out = seams.run_git(("tag", "--list", "v*"), cwd)
    tags = tuple(out.split()) if code == 0 else None
    try:
        changelog = seams.read_path(os.path.join(cwd, CHANGELOG_NAME))
    except OSError:
        changelog = None
    try:
        stamp_text = seams.stamp_text(tree) or ""
    except OSError:
        stamp_text = ""
    return ReleaseFacts(
        branch=branch,
        clean=clean,
        head=head,
        tree=tree,
        behind=behind,
        ahead=ahead,
        tags=tags,
        changelog=changelog,
        stamp_text=stamp_text,
        now=seams.now_s(),
        branch_ok=branch_ok,
        status_ok=status_ok,
        fetch_ok=fetch_ok,
    )


def apply(actions, requested, cwd, seams, out):
    """Run the release actions; returns 0, 1, or 2.

    Every step prints what it did; a failed step prints one `release:`
    line to stderr and stops, so later steps never run after an earlier
    one failed. A `git tag` failure reads as race lost (exit 2): the tag
    may have appeared between the gate and this step. No asserts: these
    steps run after the gates, against the live tree, where anything can
    change under them (and `python -O` would strip an assert away).

    A failure before the release commit leaves a half-applied tree, so
    `apply` restores the two files it may have touched
    (`git reset HEAD --` to unstage, then
    `git checkout -- pyproject.toml uv.lock`) and says so; a failure
    after the commit cannot restore and instead prints the exact unwind
    (`git reset HEAD~1`, mixed so unrelated edits survive). Either way
    the rerun refusal then describes the real tree, not the
    half-applied one. When the restore itself fails, the message says
    the tree may still be dirty and gives the manual commands instead
    of claiming a restore.
    """
    push = ""

    def fail(line):
        print(f"release: {line}", file=sys.stderr)

    def restore_half_applied():
        reset_code, reset_detail = seams.run_git(
            ("reset", "HEAD", "--", PYPROJECT_NAME, UV_LOCK_NAME), cwd
        )
        code, detail = seams.run_git(("checkout", "--", PYPROJECT_NAME, UV_LOCK_NAME), cwd)
        if reset_code == 0 and code == 0:
            return (
                f"; ran git checkout -- {PYPROJECT_NAME} {UV_LOCK_NAME} "
                "to restore the half-applied tree"
            )
        parts = []
        if reset_code != 0:
            parts.append(reset_detail.strip() or f"exit {reset_code}")
        if code != 0:
            parts.append(detail.strip() or f"exit {code}")
        problem = "; ".join(parts)
        return (
            "; warning: the half-applied tree may still be dirty "
            f"(restore failed: {problem}): "
            f"run git reset HEAD -- {PYPROJECT_NAME} {UV_LOCK_NAME} "
            f"and git checkout -- {PYPROJECT_NAME} {UV_LOCK_NAME} to finish the restore"
        )

    for action in actions:
        if isinstance(action, WriteVersion):
            try:
                current = seams.read_path(os.path.join(cwd, PYPROJECT_NAME))
            except OSError as err:
                fail(f"cannot read {PYPROJECT_NAME}: {err}")
                return 1
            updated = bump_pyproject(current, requested)
            if updated is None:
                fail(f"no [project] version line in {PYPROJECT_NAME}: refusing mid-release")
                return 1
            try:
                seams.write_path(os.path.join(cwd, PYPROJECT_NAME), updated)
            except OSError as err:
                fail(f"cannot write {PYPROJECT_NAME}: {err}{restore_half_applied()}")
                return 1
            out(
                f"release: wrote version {version_mod.format_version(requested)} to {PYPROJECT_NAME}"
            )
        elif isinstance(action, UvLock):
            code, detail = seams.run_cmd(("uv", "lock"), cwd)
            if code != 0:
                fail(f"uv lock failed: {detail.strip() or f'exit {code}'}{restore_half_applied()}")
                return 1
            out("release: re-locked: uv lock refreshed uv.lock")
        elif isinstance(action, GitCommit):
            code, detail = seams.run_git(("add", PYPROJECT_NAME, UV_LOCK_NAME), cwd)
            if code != 0:
                fail(
                    f"git add {PYPROJECT_NAME} {UV_LOCK_NAME} failed: "
                    f"{detail.strip() or f'exit {code}'}{restore_half_applied()}"
                )
                return 1
            code, detail = seams.run_git(("commit", "-m", action.message), cwd)
            if code != 0:
                fail(
                    f"git commit failed: {detail.strip() or f'exit {code}'}{restore_half_applied()}"
                )
                return 1
            out(f"release: committed: {action.message}")
        elif isinstance(action, GitTag):
            code, detail = seams.run_git(("tag", "-a", action.name, "-m", action.message), cwd)
            if code != 0:
                fail(
                    f"git tag {action.name} failed "
                    f"({detail.strip() or f'exit {code}'}): "
                    "the tag may have appeared mid-release"
                    "; to unwind the release commit, run git reset HEAD~1"
                )
                return 2
            out(f"release: tagged: {action.name}")
        elif isinstance(action, PrintPush):
            push = action.command
            out(f"release: push with: {push}")
    if not push:
        fail("the plan never printed its push command")
        return 1
    return 0


def describe_release(facts, requested, out):
    """Print what was checked, for dry runs and real runs alike."""
    last = last_tag_version(facts.tags)
    out(
        f"release: version {version_mod.format_version(requested)} "
        f"(last tag {tag_name(last) if last else 'none'})"
    )
    out(f"release: branch {facts.branch}, clean, in sync with {REMOTE}/{DEFAULT_BRANCH}")
    out(
        f"release: {CHANGELOG_NAME} carries [{version_mod.format_version(requested)}] with Highlights"
    )
    out("release: the green-matrix proof is fresh for this tree")


def release_main(args, cwd, seams, out):
    """The release flow; returns the exit code."""
    try:
        requested = parse_requested(args.version)
    except UsageError as err:
        print(f"release: {err}", file=sys.stderr)
        return 4
    facts = collect(cwd, seams)
    problems, actions = plan(facts, requested)
    if problems:
        for problem in problems:
            print(f"release: {problem}", file=sys.stderr)
        return refusal_code(facts, problems)
    describe_release(facts, requested, out)
    if args.dry_run:
        tag = tag_name(requested)
        out(
            f"release: would write version {version_mod.format_version(requested)} to {PYPROJECT_NAME}"
        )
        out("release: would re-lock: uv lock refreshes uv.lock")
        out(f"release: would commit: chore(release): {tag}")
        out(f"release: would tag: {tag}")
        out(f"release: push with: {push_command(tag)}")
        return 0
    return apply(actions, requested, cwd, seams, out)


def notes_main(args, cwd, seams):
    """Print the changelog section for `--notes VERSION`; exit 0 or 1."""
    try:
        requested = parse_requested(args.notes)
    except UsageError as err:
        print(f"release: {err}", file=sys.stderr)
        return 4
    try:
        text = seams.read_path(os.path.join(cwd, CHANGELOG_NAME))
    except OSError:
        print(f"release: no {CHANGELOG_NAME}", file=sys.stderr)
        return 1
    notes = extract_notes(text, requested)
    if notes is None:
        print(
            f"release: no [{version_mod.format_version(requested)}] section in {CHANGELOG_NAME}",
            file=sys.stderr,
        )
        return 1
    sys.stdout.write(notes)
    return 0


def main(argv=None, cwd=None, seams=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version", nargs="?", default=None, help="the release version X.Y.Z")
    parser.add_argument("--dry-run", action="store_true", help="print every step, change nothing")
    parser.add_argument(
        "--notes", default=None, metavar="VERSION", help="print the changelog section and exit"
    )
    parser.add_argument("--cwd", default=None, help="run in this checkout (default: cwd)")
    args = parser.parse_args(argv)
    where = args.cwd or (cwd or os.getcwd())
    seams = seams or Seams()
    out = lambda line: print(line)
    if args.notes is not None:
        if args.version is not None:
            print("release: --notes takes no VERSION: drop one of them", file=sys.stderr)
            return 4
        return notes_main(args, where, seams)
    if args.version is None:
        print("release: VERSION X.Y.Z required", file=sys.stderr)
        return 4
    return release_main(args, where, seams, out)


if __name__ == "__main__":
    sys.exit(main())
