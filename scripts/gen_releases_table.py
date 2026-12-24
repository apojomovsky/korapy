"""Regenerate the milestone table in `docs/30-releases.md`.

The milestones live on the tracker, not in the repository, so their due
dates and issue counts drift without anyone touching the tree. This
script reads them with `gh` and rewrites the table between the markers
in the doc, which owns nothing but prose around it. Run this from the
repository root whenever a milestone opens, closes, retitles, or gains
a due date:

    uv run --locked python scripts/gen_releases_table.py

When a milestone opens or retitles, add its scope to `scope_of` below:
unknown titles render a blank Scope cell and fail `--check` by name.

The doc must carry each marker exactly once, start before end. A
missing, reversed or duplicated marker exits 4 before any fetch or
write: with two candidates the script cannot tell which span is the
table, and picking one could overwrite prose.

With `--check` it exits nonzero and names the drift instead of writing.
The repository (owner and name) is read from the checkout, so the doc
never carries it.
"""

import argparse
import datetime
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "30-releases.md"
TABLE_START = "<!-- releases-table:start -->"
TABLE_END = "<!-- releases-table:end -->"
DATE_LINE = "Counts as of"


def run(args):
    """One `gh` call; a failure exits 3, never half a table."""
    proc = subprocess.run(args, capture_output=True, text=True, cwd=ROOT)
    if proc.returncode != 0:
        print(f"gh failed: {proc.stderr.strip()}", file=sys.stderr)
        raise SystemExit(3)
    return proc.stdout


def fetch_milestones():
    repo = json.loads(run(["gh", "repo", "view", "--json", "nameWithOwner"]))["nameWithOwner"]
    raw = run(["gh", "api", f"repos/{repo}/milestones?state=open&per_page=100", "--paginate"])
    return json.loads(raw)


def scope_of(title):
    """The one-line scope each milestone row carries, keyed by title.

    Extend this map for every new or retitled milestone: an unknown
    title renders a blank Scope cell and fails `--check` by name.
    """
    scopes = {
        "v0.2.0 Safe and cheap": "safe and cheap passes",
        "v0.3.0 Visible": "the visible dashboard",
        "v0.4.0 Self-driving": "the self-driving loop",
        "v0.5.0 Onboard and extend": "onboarding and extension",
        "Housekeeping": "cleanup riding along",
    }
    return scopes.get(title, "")


def unknown_titles(milestones):
    """Titles with no scope entry, in tracker order without repeats.

    A retitled milestone renders a blank Scope cell, so the caller warns
    naming each one instead of shipping the blank silently. A milestone
    with no title at all is a tracker-data problem, not a scope-mapping
    gap, so blank titles are skipped. Whitespace-only titles count as
    blank: no meaningful `scope_of` key could ever silence the warning.
    """
    unknowns = []
    seen = set()
    for entry in milestones:
        title = entry.get("title") or ""
        if not title.strip() or title in seen:
            continue
        seen.add(title)
        if not scope_of(title):
            unknowns.append(title)
    return unknowns


def render(milestones, as_of=None):
    """The table body, earliest due date first, undated rows last."""
    if as_of is None:
        as_of = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    lines = [f"{DATE_LINE} {as_of}.", ""]
    lines.append("| Milestone | Scope | Due | Open | Closed |")
    lines.append("| --- | --- | --- | --- | --- |")

    def key(entry):
        due = entry.get("due_on") or ""
        return (not due, due, entry.get("title") or "")

    for entry in sorted(milestones, key=key):
        title = entry.get("title") or ""
        due = (entry.get("due_on") or "")[:10] or "none"
        lines.append(
            f"| `{title}` | {scope_of(title)} "
            f"| {due} | {entry.get('open_issues', 0)} | {entry.get('closed_issues', 0)} |"
        )
    return "\n".join(lines) + "\n"


def markers_ok(text):
    """Whether each marker appears exactly once, start before end."""
    return (
        text.count(TABLE_START) == 1
        and text.count(TABLE_END) == 1
        and text.index(TABLE_START) < text.index(TABLE_END)
    )


def table_in(text):
    start = text.index(TABLE_START) + len(TABLE_START)
    end = text.index(TABLE_END)
    return text[start:end].strip("\n") + "\n"


def without_date(table):
    """The table without its snapshot date line, for drift comparison.

    The `Counts as of` line moves every calendar day with no tracker
    change, so `--check` compares without it and never cries drift
    overnight.
    """
    kept = [line for line in table.splitlines() if not line.startswith(DATE_LINE)]
    return "\n".join(kept) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Regenerate the milestone table in docs/30-releases.md."
    )
    parser.add_argument(
        "--check", action="store_true", help="fail when the table drifts instead of writing"
    )
    args = parser.parse_args(argv)
    text = DOC.read_text(encoding="utf-8")
    if not markers_ok(text):
        print(
            "docs/30-releases.md needs each releases-table marker exactly once, "
            "start before end; not writing",
            file=sys.stderr,
        )
        raise SystemExit(4)
    milestones = fetch_milestones()
    unknowns = unknown_titles(milestones)
    for title in unknowns:
        print(f"warning: no scope for milestone {title!r}; add it to scope_of", file=sys.stderr)
    rendered = render(milestones)
    if args.check:
        if unknowns:
            names = ", ".join(repr(title) for title in unknowns)
            raise SystemExit(
                f"docs/30-releases.md has milestones with no scope entry: {names}; "
                "add them to scope_of in scripts/gen_releases_table.py"
            )
        if without_date(table_in(text)) != without_date(rendered):
            raise SystemExit(
                "docs/30-releases.md milestone table drifted; run scripts/gen_releases_table.py"
            )
        return 0
    start = text.index(TABLE_START) + len(TABLE_START)
    end = text.index(TABLE_END)
    DOC.write_text(text[:start] + "\n" + rendered + text[end:], encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
