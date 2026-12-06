#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Generate a Keep a Changelog CHANGELOG.md from Conventional Commit history.

Pure core (commits in, a structured release out) plus one thin git seam.
Standard library only. No network, no GitHub calls: issue numbers link to
relative `../../issues/N` targets (or to `--repo-url`), so the output carries
no host or owner names.

Sections follow the commit type: Added (feat), Fixed (fix), Security (a fix
whose scope is security sensitive, whose ticket is labelled security, or
whose text names one), Changed (refactor, perf, revert), Documentation
(docs). Test, build, chore and ci commits collapse to one counting line.
A trailing `!` or a `BREAKING CHANGE` footer puts the entry in the Breaking
Changes section, which renders first. Entries sharing a scope render under
one scope heading once the scope has three or more entries.

Noise folds into the ticket it belongs to and never lists on its own: merge
commits, `Revert "..."` wrappers, Unreleased-regen commits (`docs(26)`
subjects starting with "regenerate Unreleased"), and review-findings
follow-ups (a ticket with several commits appears once, under its most
descriptive breaking commit when the ticket has one). A ticket whose
commits are all review flavored still appears once, so no ticket is
silently dropped; a ticket with only merge commits, only `Revert "..."`
wrappers, or only regen commits has no reader-facing change of its own
and lists nothing, which keeps committing a regen from invalidating the
file it just wrote.

`render` prints one release. `update` regenerates only the Unreleased
section of CHANGELOG.md, between the generated markers, and never touches
the Highlights paragraph above them.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Mapping, NamedTuple, Sequence

SECURITY_SCOPES: tuple[str, ...] = ("serve", "gh")
OTHER_TYPES: frozenset[str] = frozenset({"test", "build", "chore", "ci"})
SECTION_ORDER: tuple[str, ...] = (
    "Breaking Changes",
    "Added",
    "Fixed",
    "Security",
    "Changed",
    "Documentation",
)
SECTION_KEYS: dict[str, str] = {
    "Breaking Changes": "breaking",
    "Added": "added",
    "Fixed": "fixed",
    "Security": "security",
    "Changed": "changed",
    "Documentation": "documentation",
}

GEN_START = "<!-- changelog:generated:start -->"
GEN_END = "<!-- changelog:generated:end -->"
BASELINE_RE = re.compile(r"<!-- changelog:baseline:\s*([0-9a-f]{4,40})\s*-->")
TICKET_RE = re.compile(r"\(#(\d+)\)")
SUBJECT_RE = re.compile(
    r"^(feat|fix|docs|test|ci|build|chore|refactor|perf|revert)"
    r"(\(([^)]*)\))?(!)?:\s+(\S.*)$"
)
MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+)\b")
BRANCH_TICKET_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])"
    r"(?:feat|fix|docs|test|ci|build|chore|refactor|perf|revert)/(\d+)-"
)
REVIEW_RE = re.compile(
    r"(?i)\breview\s+(findings|gaps|feedback|comments)\b"
    r"|\bround[-\s]?\d+\s+review\b"
    r"|\breview\s+round\b"
)
REGEN_RE = re.compile(r"(?i)^regenerat\w*\s+unreleased\b")
SECURITY_TEXT_RE = re.compile(r"(?i)\bsecurity\b|\bCVE-\d|\bvulnerab\w*\b")
BREAKING_RE = re.compile(r"(?im)^breaking[ -]change\s*:")
REMOTE_SSH_RE = re.compile(r"^(?:[^@:/]+@)?([^:/]+):(.*)$")
LOG_SEP = "\x1f"
LOG_END = "\x1e"

HIGHLIGHTS_PLACEHOLDER = "No highlights recorded yet."


class Commit(NamedTuple):
    sha: str
    subject: str
    body: str = ""


class Parsed(NamedTuple):
    kind: str
    type: str
    scope: str | None
    breaking: bool
    summary: str
    tickets: tuple[int, ...]


class Entry(NamedTuple):
    ticket: int | None
    link: int | None
    scope: str | None
    summary: str
    section: str
    breaking: bool


class Group(NamedTuple):
    scope: str
    entries: tuple[Entry, ...]


class Section(NamedTuple):
    title: str
    singles: tuple[Entry, ...]
    groups: tuple[Group, ...]


class Release(NamedTuple):
    version: str
    date: str | None
    sections: tuple[Section, ...]
    other_count: int


def parse_subject(subject: str) -> Parsed:
    """Split a commit subject into kind, type, scope, summary and tickets."""
    if subject.startswith("Merge "):
        tickets: list[int] = []
        match = MERGE_PR_RE.search(subject)
        if match:
            tickets.append(int(match.group(1)))
        for source in (TICKET_RE.findall(subject), BRANCH_TICKET_RE.findall(subject)):
            for found in source:
                number = int(found)
                if number not in tickets:
                    tickets.append(number)
        return Parsed("merge", "", None, False, subject, tuple(tickets))
    if subject.startswith('Revert "'):
        return Parsed(
            "revert", "", None, False, subject, tuple(int(n) for n in TICKET_RE.findall(subject))
        )
    match = SUBJECT_RE.match(subject)
    if match:
        type_, _, scope, bang, rest = match.groups()
        summary = re.sub(r"(\s*\(#\d+\))+\s*$", "", rest)
        return Parsed(
            "conventional",
            type_,
            scope or None,
            bool(bang),
            summary,
            tuple(int(n) for n in TICKET_RE.findall(subject)),
        )
    return Parsed(
        "other", "", None, False, subject, tuple(int(n) for n in TICKET_RE.findall(subject))
    )


def is_review_flavored(summary: str) -> bool:
    """Whether a summary reads as review process rather than a change."""
    return REVIEW_RE.search(summary) is not None


def is_regen_flavored(summary: str) -> bool:
    """Whether a summary starts as an Unreleased regen rather than a change.

    The match is anchored to the start, so a reader-facing summary that
    merely mentions regeneration mid-sentence ("stop regenerate
    Unreleased ...", "do not regenerate Unreleased ...") is not regen
    flavored. Whether the commit folds also needs its type and scope
    (see `section_for`): only the `docs(26)` regen shape folds.
    """
    return REGEN_RE.search(summary) is not None


def is_breaking(parsed: Parsed, body: str) -> bool:
    """A `!` marker or a `BREAKING CHANGE` footer breaks the release."""
    return parsed.breaking or BREAKING_RE.search(body or "") is not None


def is_security(
    parsed: Parsed,
    body: str,
    security_scopes: tuple[str, ...] = SECURITY_SCOPES,
    security_tickets: frozenset[int] = frozenset(),
) -> bool:
    """Whether a fix belongs in Security: scope, ticket label, or text."""
    if parsed.scope in security_scopes:
        return True
    if security_tickets.intersection(parsed.tickets):
        return True
    return SECURITY_TEXT_RE.search(f"{parsed.summary}\n{body or ''}") is not None


def section_for(
    parsed: Parsed,
    body: str,
    security_scopes: tuple[str, ...] = SECURITY_SCOPES,
    security_tickets: frozenset[int] = frozenset(),
) -> str | None:
    """The release section for one commit, or None when it never lists.

    Only the `docs(26)` regen shape folds: a regen rewrites the
    generated block the next `update` would write anyway, so it carries
    no reader-facing change of its own. Anything else whose summary
    mentions regeneration (another type or scope, a negation, or a
    non-conventional subject) lists normally, and a breaking-marked
    regen still folds (regen wins over breaking).
    """
    if parsed.kind in ("merge", "revert"):
        return None
    if (
        parsed.kind == "conventional"
        and parsed.type == "docs"
        and parsed.scope == "26"
        and is_regen_flavored(parsed.summary)
    ):
        return None
    if is_breaking(parsed, body):
        return "breaking"
    if parsed.type in OTHER_TYPES:
        return "other"
    if parsed.type == "feat":
        return "added"
    if parsed.type == "fix":
        if is_security(parsed, body, security_scopes, security_tickets):
            return "security"
        return "fixed"
    if parsed.type in ("refactor", "perf", "revert"):
        return "changed"
    if parsed.type == "docs":
        return "documentation"
    return "changed"


def build_release(
    commits: Sequence[Commit],
    version: str = "Unreleased",
    date: str | None = None,
    security_scopes: tuple[str, ...] = SECURITY_SCOPES,
    security_tickets: frozenset[int] = frozenset(),
) -> Release:
    """Fold commits into one structured release.

    Commits group by their first ticket number (unticketed commits stand
    alone keyed by sha). Each group yields at most one entry: merge, revert,
    and regen commits never represent a group, breaking commits win over
    non-breaking ones, review-flavored commits lose to descriptive ones,
    and other-type commits count toward the collapsed line instead of
    listing. Groups are read in input order, so the representative is the
    newest descriptive breaking commit when the ticket has one, else the
    newest descriptive commit; sections sort by ticket, so the output is
    stable for the same input.
    """
    groups: dict[str, list[tuple[int, Commit, Parsed, str]]] = {}
    other_count = 0
    for position, commit in enumerate(commits):
        parsed = parse_subject(commit.subject)
        section = section_for(parsed, commit.body, security_scopes, security_tickets)
        if section == "other":
            other_count += 1
            continue
        key = ticket_key(parsed, commit.sha)
        if section is None:
            groups.setdefault(key, []).append((-1, commit, parsed, ""))
            continue
        groups.setdefault(key, []).append((position, commit, parsed, section))
    sections: list[Section] = []
    for title in SECTION_ORDER:
        key = SECTION_KEYS[title]
        entries: list[Entry] = []
        for members in groups.values():
            pick = pick_representative(members)
            if pick is None or pick.section != key:
                continue
            entries.append(pick)
        if entries:
            sections.append(group_section(title, entries))
    return Release(version, date, tuple(sections), other_count)


def ticket_key(parsed: Parsed, sha: str) -> str:
    """The grouping key: first ticket number, else the commit sha."""
    if parsed.tickets:
        return f"#{parsed.tickets[0]}"
    return f"sha:{sha}"


def pick_representative(
    members: list[tuple[int, Commit, Parsed, str]],
) -> Entry | None:
    """The one entry for a ticket group: breaking commits win, then newest wins."""
    candidates = [
        (
            section != "breaking",
            1 if is_review_flavored(parsed.summary) else 0,
            position,
            parsed,
            section,
        )
        for position, _, parsed, section in members
        if position >= 0
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    _, _, _, parsed, section = candidates[0]
    return Entry(
        ticket=parsed.tickets[0] if parsed.tickets else None,
        link=parsed.tickets[-1] if parsed.tickets else None,
        scope=parsed.scope,
        summary=parsed.summary,
        section=section,
        breaking=section == "breaking",
    )


def entry_sort_key(entry: Entry) -> tuple[bool, int, int, str]:
    """Ticketed entries first by ticket, then unticketed by summary."""
    return (
        entry.ticket is None,
        entry.ticket or 0,
        entry.link or 0,
        entry.summary,
    )


def group_section(title: str, entries: list[Entry]) -> Section:
    """Split a section into singles and scope groups of three or more."""
    counts: dict[str, int] = {}
    for entry in entries:
        if entry.scope:
            counts[entry.scope] = counts.get(entry.scope, 0) + 1
    grouped = {scope for scope, count in counts.items() if count >= 3}
    singles = sorted(
        (entry for entry in entries if entry.scope not in grouped),
        key=entry_sort_key,
    )
    groups = tuple(
        Group(
            scope,
            tuple(
                sorted(
                    (entry for entry in entries if entry.scope == scope),
                    key=entry_sort_key,
                )
            ),
        )
        for scope in sorted(grouped)
    )
    return Section(title, tuple(singles), groups)


def entry_count(release: Release) -> int:
    """Every listed entry across singles and scope groups."""
    return sum(
        len(section.singles) + sum(len(group.entries) for group in section.groups)
        for section in release.sections
    )


def issue_link(number: int, repo_url: str | None = None, relative_links: bool = False) -> str:
    """The link text for one issue or pull request number."""
    if relative_links:
        return f"[#{number}](../../issues/{number})"
    if repo_url:
        return f"[#{number}]({repo_url.rstrip('/')}/issues/{number})"
    return f"#{number}"


def render_entry(
    entry: Entry,
    show_scope: bool,
    repo_url: str | None = None,
    relative_links: bool = False,
) -> str:
    """One list line: the subject without its type, then the number."""
    if entry.scope and show_scope:
        text = f"{entry.scope}: {entry.summary}"
    else:
        text = entry.summary
    if entry.ticket is None:
        return f"- {text}"
    link = issue_link(entry.link or entry.ticket, repo_url, relative_links)
    return f"- {text} ({link})"


def render_body(
    release: Release,
    repo_url: str | None = None,
    relative_links: bool = False,
) -> str:
    """The sections and the collapsed line, without the version heading."""
    lines: list[str] = []
    for section in release.sections:
        if lines:
            lines.append("")
        lines.append(f"### {section.title}")
        lines.append("")
        for entry in section.singles:
            lines.append(render_entry(entry, True, repo_url, relative_links))
        for index, group in enumerate(section.groups):
            if section.singles or index > 0:
                lines.append("")
            lines.append(f"#### {group.scope}")
            lines.append("")
            for entry in group.entries:
                lines.append(render_entry(entry, False, repo_url, relative_links))
    if release.other_count:
        if lines:
            lines.append("")
        noun = "commit" if release.other_count == 1 else "commits"
        lines.append(f"- {release.other_count} test, build, chore and ci {noun}.")
    return "\n".join(lines) + ("\n" if lines else "")


def render_release(
    release: Release,
    repo_url: str | None = None,
    relative_links: bool = False,
    details: str | None = None,
) -> str:
    """The full release: version heading plus body, optionally collapsed."""
    if release.version == "Unreleased":
        head = "## [Unreleased]\n"
    elif release.date:
        head = f"## [{release.version}] - {release.date}\n"
    else:
        head = f"## [{release.version}]\n"
    body = render_body(release, repo_url, relative_links)
    if details is not None:
        body = f"<details>\n<summary>{details}</summary>\n\n{body}\n</details>\n"
    if not body:
        return head
    return head + "\n" + body


class GitError(Exception):
    """A git call the seam could not complete."""


def clean_git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment without repo GIT_* entries, like gitenv.

    `GIT_CONFIG_NOSYSTEM` survives: it selects which config files git
    reads, not which repo git resolves against, so dropping it would
    silently re-enable the system config the caller chose to ignore.
    """
    src = os.environ if env is None else env
    return {
        key: value
        for key, value in src.items()
        if not key.startswith("GIT_") or key == "GIT_CONFIG_NOSYSTEM"
    }


def run_git(args: Sequence[str], cwd: str) -> str:
    """The one git seam: every subprocess call goes through here."""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env=clean_git_env(),
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise GitError(f"git {' '.join(args)} failed: {err}") from err
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def read_commits(
    cwd: str,
    since: str | None = None,
    until: str = "HEAD",
    run: Callable[[Sequence[str], str], str] = run_git,
) -> list[Commit]:
    """Commits in `since..until` (or all reachable from `until`), newest first."""
    rev = until if since is None else f"{since}..{until}"
    out = run(["log", f"--format=%H{LOG_SEP}%s{LOG_SEP}%b{LOG_END}", rev], cwd)
    commits: list[Commit] = []
    for record in out.split(LOG_END):
        if not record.strip():
            continue
        parts = record.strip("\n").split(LOG_SEP)
        sha = parts[0].strip()
        subject = parts[1].strip() if len(parts) > 1 else ""
        body = parts[2] if len(parts) > 2 else ""
        if not sha:
            continue
        commits.append(Commit(sha, subject, body.strip("\n")))
    return commits


def last_tag(cwd: str, run: Callable[[Sequence[str], str], str] = run_git) -> str | None:
    """The newest reachable tag, or None when the history has no tags."""
    try:
        return run(["describe", "--tags", "--abbrev=0"], cwd).strip() or None
    except GitError:
        return None


def parse_remote_url(url: str) -> str | None:
    """An origin URL to its `https://host/owner/repo` base, else None."""
    url = url.strip()
    if url.startswith("ssh://"):
        rest = url[len("ssh://") :]
        host_part, _, path = rest.partition("/")
        host = host_part.split("@")[-1]
        path = path[:-4] if path.endswith(".git") else path
        if host and path and "/" in path:
            return f"https://{host}/{path}"
        return None
    if url.startswith("https://") or url.startswith("http://"):
        path = url[:-4] if url.endswith(".git") else url
        return path.rstrip("/")
    match = REMOTE_SSH_RE.match(url)
    if match and "/" in match.group(2):
        path = match.group(2)
        path = path[:-4] if path.endswith(".git") else path
        return f"https://{match.group(1)}/{path}"
    return None


def remote_base_url(cwd: str, run: Callable[[Sequence[str], str], str] = run_git) -> str | None:
    """The origin remote as an issue-link base, or None when unknown."""
    try:
        return parse_remote_url(run(["remote", "get-url", "origin"], cwd))
    except GitError:
        return None


def baseline_sha(path: Path | str) -> str | None:
    """The baseline boundary recorded in the changelog, if any."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return None
    match = BASELINE_RE.search(text)
    return match.group(1) if match else None


def default_since(
    cwd: str,
    changelog_path: Path | str,
    run: Callable[[Sequence[str], str], str] = run_git,
) -> str | None:
    """Where Unreleased starts: the last tag, the baseline, or the root."""
    tag = last_tag(cwd, run)
    if tag:
        return tag
    return baseline_sha(changelog_path)


def skeleton() -> str:
    """The changelog a missing file starts from."""
    return (
        "# Changelog\n"
        "\n"
        "All notable changes to this project are documented here. The format\n"
        "follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).\n"
        "Entries are generated from Conventional Commit subjects by\n"
        "`scripts/changelog.py` (see `docs/26-changelog.md`): do not hand-edit\n"
        "between the generated markers.\n"
        "\n"
        "## [Unreleased]\n"
        "\n"
        "### Highlights\n"
        "\n"
        f"{HIGHLIGHTS_PLACEHOLDER}\n"
        "\n"
        f"{GEN_START}\n"
        f"{GEN_END}\n"
    )


def splice_generated(original: str, body: str) -> str:
    """Replace the generated block, creating the section when needed."""
    if body and not body.endswith("\n"):
        body += "\n"
    if GEN_START in original:
        pre, _, post = original.partition(GEN_START)
        _, found, rest = post.partition(GEN_END)
        if found:
            return f"{pre}{GEN_START}\n{body}{GEN_END}{rest}"
        stripped = post.lstrip("\n")
        return f"{pre}{GEN_START}\n{body}{GEN_END}\n{stripped}"
    match = re.search(r"(?m)^## \[Unreleased\]\s*$", original)
    if match:
        start = match.end()
        following = re.search(r"(?m)^## ", original[start:])
        end = start + following.start() if following else len(original)
        head = original[:end].rstrip("\n")
        tail = original[end:].lstrip("\n")
        block = f"{GEN_START}\n{body}{GEN_END}\n"
        if tail:
            return f"{head}\n\n{block}\n{tail}"
        return f"{head}\n\n{block}"
    section = (
        "## [Unreleased]\n"
        "\n"
        "### Highlights\n"
        "\n"
        f"{HIGHLIGHTS_PLACEHOLDER}\n"
        "\n"
        f"{GEN_START}\n"
        f"{body}{GEN_END}\n"
    )
    first = re.search(r"(?m)^## ", original)
    if first:
        head = original[: first.start()].rstrip("\n")
        return f"{head}\n\n{section}\n{original[first.start() :]}"
    return original.rstrip("\n") + f"\n\n{section}"


def update_file(path: Path | str, body: str) -> bool:
    """Regenerate only the generated block; True when the file changed.

    The write goes to a temporary file in the same directory followed by
    an atomic rename, so a kill mid-write never leaves a truncated file.
    """
    target = Path(path)
    original = target.read_text(encoding="utf-8") if target.exists() else skeleton()
    updated = splice_generated(original, body)
    if updated == original:
        return False
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(target.parent),
        prefix=target.name + ".",
        suffix=".tmp",
        delete=False,
    )
    try:
        with tmp:
            tmp.write(updated)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, target)
    except BaseException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    return True


def add_range_flags(parser: argparse.ArgumentParser) -> None:
    """The commit range both verbs read: `--from` and `--to` (a tag or sha)."""
    parser.add_argument(
        "--from",
        dest="since",
        default=None,
        help="first commit (exclusive); default: last tag, baseline, or root",
    )
    parser.add_argument(
        "--to",
        default="HEAD",
        help="last commit (default: HEAD)",
    )


def add_link_flags(parser: argparse.ArgumentParser) -> None:
    """How issue numbers link: an explicit base URL or relative targets."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--repo-url",
        default=None,
        help="issue link base, for example https://example.com/demo/repo",
    )
    group.add_argument(
        "--relative-links",
        action="store_true",
        help="link ../../issues/N (no host or owner names in the output)",
    )


def add_security_flags(parser: argparse.ArgumentParser) -> None:
    """The configurable security scopes and ticket labels."""
    parser.add_argument(
        "--security-scope",
        action="append",
        default=[],
        help="a fix scope that lands in Security (repeatable)",
    )
    parser.add_argument(
        "--security-ticket",
        action="append",
        type=int,
        default=[],
        help="a ticket number labelled security (repeatable)",
    )


def resolve_link_base(args: argparse.Namespace, cwd: str) -> tuple[str | None, bool]:
    """The link base for one run: explicit, relative, or the origin remote."""
    if args.relative_links:
        return None, True
    if args.repo_url:
        return args.repo_url, False
    return remote_base_url(cwd), False


def resolve_scopes(args: argparse.Namespace) -> tuple[str, ...]:
    """The security scopes: explicit flags win over the default list."""
    if args.security_scope:
        return tuple(args.security_scope)
    return SECURITY_SCOPES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="changelog",
        description="Generate Keep a Changelog Markdown from Conventional Commits.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    render = sub.add_parser("render", help="print one release to stdout")
    add_range_flags(render)
    render.add_argument("--version", default="Unreleased", help="release version")
    render.add_argument("--date", default=None, help="release date (YYYY-MM-DD)")
    render.add_argument(
        "--details",
        default=None,
        help="wrap the list in a collapsed block with this summary",
    )
    add_link_flags(render)
    add_security_flags(render)
    update = sub.add_parser("update", help="regenerate only the Unreleased section of a changelog")
    add_range_flags(update)
    update.add_argument("--file", default="CHANGELOG.md", help="changelog to update")
    add_link_flags(update)
    add_security_flags(update)
    return parser


def is_bad_revision(err: GitError) -> bool:
    """Whether a git failure names an unknown revision, not an unreachable host.

    A `--from` or `--to` ref that names no commit is caller usage error
    (exit 4); a git call that cannot reach its repo or remote is exit 3.
    """
    text = str(err).lower()
    return "unknown revision" in text or "bad revision" in text


def main(argv: Sequence[str] | None = None, cwd: str | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as err:
        return 0 if err.code == 0 else 4
    here = cwd or os.getcwd()
    try:
        return cmd_render(args, here) if args.command == "render" else cmd_update(args, here)
    except GitError as err:
        print(f"changelog: {err}", file=sys.stderr)
        return 4 if is_bad_revision(err) else 3


def cmd_render(args: argparse.Namespace, cwd: str) -> int:
    repo_url, relative = resolve_link_base(args, cwd)
    commits = read_commits(cwd, since=args.since, until=args.to)
    release = build_release(
        commits,
        version=args.version,
        date=args.date,
        security_scopes=resolve_scopes(args),
        security_tickets=frozenset(args.security_ticket or ()),
    )
    sys.stdout.write(
        render_release(release, repo_url=repo_url, relative_links=relative, details=args.details)
    )
    return 0


def cmd_update(args: argparse.Namespace, cwd: str) -> int:
    file = args.file if os.path.isabs(args.file) else os.path.join(cwd, args.file)
    since = args.since or default_since(cwd, file)
    repo_url, relative = resolve_link_base(args, cwd)
    commits = read_commits(cwd, since=since, until=args.to)
    release = build_release(
        commits,
        version="Unreleased",
        security_scopes=resolve_scopes(args),
        security_tickets=frozenset(args.security_ticket or ()),
    )
    body = render_body(release, repo_url=repo_url, relative_links=relative)
    changed = update_file(file, body)
    state = "updated" if changed else "already current"
    print(
        f"changelog: {state} {args.file} ({len(commits)} commits, {entry_count(release)} entries)"
    )
    return 0 if changed else 1


if __name__ == "__main__":
    sys.exit(main())
