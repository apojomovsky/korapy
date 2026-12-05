"""The ticket lint: six earned rules over a ticket draft or issue.

Each rule traces to an incident in `docs/ticketing.md` (the boy-scout
rule: an incident that exposes a gap ships its rule and its check
together). `lint` is the pure core over plain data; the one injected
seam is the tracker object R2 resolves bare `#N` refs through, so
tests pass a fake and production passes the real tracker, never `gh`
directly. `refuses` is the pre-filing check every filer runs by hand
before filing an issue: R1 refuses, the rest only warn. Nothing in
the tool files issues, so no verb runs this gate; it is a must-do
step documented in `docs/ticketing.md`. `kinds_tracker` adapts a
plain `{(repo, number): kind}` map (the doctor row reads its kinds
from the local board store) to that same seam. The `ticket lint`
verb below lints a draft file or an open issue by number.
"""

import argparse
import json
import re
import sys
from types import SimpleNamespace
from typing import NamedTuple

from korapy import ordering
from korapy import prose
from korapy import tracker as iface
from korapy.github import gh

OK, FINDINGS, TRACKER, USAGE = 0, 1, 3, 4

#: The version stamped on every `--json` document.
SCHEMA_VERSION = 1

#: The lint rules, in report order. `docs/ticketing.md` carries one
#: `## Rn` section per rule; the agreement test pins the two together.
RULES = ("R1", "R2", "R3", "R4", "R5", "R6")

#: One short name per rule for the text and JSON reports.
RULE_NAMES = {
    "R1": "privacy",
    "R2": "refs",
    "R3": "dependencies",
    "R4": "acceptance",
    "R5": "pickup",
    "R6": "terms",
}

#: The issue types the loop picks up. Anything else (a question, a
#: chore without one of these labels) reads as missing its type.
TICKET_TYPES = ("bug", "enhancement")


class Finding(NamedTuple):
    """One rule's verdict: which rule, what it saw, how to fix it."""

    rule: str
    detail: str
    fix: str


def refuses(findings) -> bool:
    """Whether the findings refuse a filing: R1 does, the rest only warn."""
    return any(finding.rule == "R1" for finding in findings)


#: An email address. The generic stand-ins below never count: they are
#: the documented example values, not someone's address.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

#: Address domains a draft may carry: the documentation domains and
#: the project's own invalid domain for example addresses.
_GENERIC_DOMAINS = ("example.com", "example.net", "example.org")

#: Generic domain suffixes a draft may carry: example and test names.
_GENERIC_SUFFIXES = (".invalid", ".test", ".example")

#: Home directory roots, built from parts so this tree carries no
#: literal home path (the pre-commit scan refuses those literals).
_HOME_ROOTS = ("/" + "home/", "/" + "Users/")

#: A home path: a root above plus its first component, `$HOME`, or
#: `~` with a path after it (a bare `~`, as in `A ~ B`, is prose, not
#: a path). The `~/.config/korapy/` stand-in never counts.
_HOME_RE = re.compile(
    "(?<!\\w)(?:"
    + "|".join(re.escape(root) for root in _HOME_ROOTS)
    + r"[\w.~-]+|\$HOME\b|~(?:/[\w.~-]+)+(?![\w])"
    + ")"
)

#: An IPv4 address, octets validated below.
_IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")

#: Documentation IPv4 prefixes a draft may carry.
_DOC_IPV4_PREFIXES = (("192", "0", "2"), ("198", "51", "100"), ("203", "0", "113"))

#: An IPv6 candidate: two or more colon-separated groups. Validated by
#: `_ipv6_groups` below, so a clock time never counts (too few groups
#: without `::`).
_IPV6_RE = re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f:.]*(?![\w:.])")

#: Hex digits, for the group validation below.
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")

#: A private host name: a dotted name under a private suffix
#: (including tailnet `ts.net` names). A bare host name cannot be told
#: from a word, so only these suffixes count.
_HOST_RE = re.compile(
    r"\b((?:[\w-]+\.)+(?:local|lan|home|internal|intranet|corp|ts\.net))\b",
    re.IGNORECASE,
)

#: An `@handle` mention outside an email address.
_HANDLE_RE = re.compile(r"(?<![\w/@])@([\w-]+)")

#: A quota or usage percentage tied to a deployment, either order. The
#: number sits within a few words of the keyword: a percentage further
#: out reads as prose the check cannot tie to a deployment (documented
#: in `docs/ticketing.md` R1, the way host names are).
_QUOTA_RE = re.compile(
    r"(?i)\b(?:quota|usage)\b[^\n]{0,12}?\d+(?:\.\d+)?\s*%"
    r"|\d+(?:\.\d+)?\s*%[^\n]{0,12}?\b(?:quota|usage)\b"
)


def _line_no(body, pos) -> int:
    """The 1-based line number of `pos` in `body`."""
    return body.count("\n", 0, pos) + 1


def _email_generic(address) -> bool:
    """Whether an address is a documented stand-in, never private."""
    domain = address.rsplit("@", 1)[-1].lower()
    if domain in _GENERIC_DOMAINS:
        return True
    return any(domain == suffix[1:] or domain.endswith(suffix) for suffix in _GENERIC_SUFFIXES)


def _ipv4_doc(octets) -> bool:
    """Whether an IPv4 quad is loopback, unspecified or documentation."""
    if octets[0] == "127" or list(octets) == ["0", "0", "0", "0"]:
        return True
    return any(tuple(octets[: len(prefix)]) == prefix for prefix in _DOC_IPV4_PREFIXES)


def _ipv6_groups(candidate) -> list[str] | None:
    """Eight hex groups for a candidate address, or None when invalid.

    Handles `::` compression and an embedded IPv4 tail (counted as two
    groups). Anything else with the wrong group count, an empty group
    outside `::`, a non-hex digit or a second `::` is not an address.
    """
    text = candidate
    if "." in text:
        tail = text.rsplit(":", 1)[-1]
        quads = tail.split(".")
        if len(quads) != 4 or any(not part.isdigit() or int(part) > 255 for part in quads):
            return None
        first = int(quads[0]) * 256 + int(quads[1])
        second = int(quads[2]) * 256 + int(quads[3])
        text = text[: -len(tail)] + f"{first:04x}:{second:04x}"
    if text.count("::") > 1:
        return None
    if "::" in text:
        head, _, rest = text.partition("::")
        hgroups = head.split(":") if head else []
        tgroups = rest.split(":") if rest else []
        if len(hgroups) + len(tgroups) > 7:
            return None
        groups = hgroups + ["0"] * (8 - len(hgroups) - len(tgroups)) + tgroups
    else:
        groups = text.split(":")
        if len(groups) != 8:
            return None
    if any(not group or len(group) > 4 for group in groups):
        return None
    if any(char not in _HEX_DIGITS for group in groups for char in group):
        return None
    return [group.lower().zfill(4) for group in groups]


def _ipv6_doc(groups) -> bool:
    """Whether IPv6 groups are loopback, unspecified or documentation.

    Mirrors `_ipv4_doc`: the all-zero and `::1` forms, the `2001:db8`
    documentation prefix, and the IPv4-mapped forms of the same IPv4
    exclusions (a mapped loopback reads as loopback, never as a leak).
    """
    if all(group == "0000" for group in groups):
        return True
    if groups == ["0000"] * 7 + ["0001"]:
        return True
    if groups[0] == "2001" and groups[1] == "0db8":
        return True
    if groups[:5] == ["0000"] * 5 and groups[5] in ("0000", "ffff"):
        quads = [
            str(int(groups[6][:2], 16)),
            str(int(groups[6][2:], 16)),
            str(int(groups[7][:2], 16)),
            str(int(groups[7][2:], 16)),
        ]
        return _ipv4_doc(quads)
    return False


def check_r1(body, *, owner="") -> Finding | None:
    """The R1 privacy finding, or None when the body carries no private data.

    Email addresses (minus the generic stand-ins), home paths, IP
    addresses both v4 and v6 (minus loopback, unspecified and
    documentation ranges), private host names, `@handle` mentions
    naming anyone but the repository owner, and quota or usage
    percentages tied to a deployment each fire: the repository is
    public, so none of these may be filed. Everything scans the raw
    body except handles: a leak inside fenced code is still a leak,
    but a decorator in pasted code (`@app.task`) is not a mention, so
    handles read the text outside code spans, the way `bare_refs`
    does, with true line numbers.
    """
    hits = []
    email_spans = []
    for match in _EMAIL_RE.finditer(body):
        if _email_generic(match.group(0)):
            continue
        email_spans.append(match.span())
        hits.append(f"email address (line {_line_no(body, match.start())})")

    def _inside_email(span) -> bool:
        return any(start <= span[0] and span[1] <= end for start, end in email_spans)

    for match in _HOME_RE.finditer(body):
        if _inside_email(match.span()):
            continue
        if body.startswith("~/.config/korapy/", match.start()):
            continue
        hits.append(f"home path (line {_line_no(body, match.start())})")
    for match in _IPV4_RE.finditer(body):
        if _inside_email(match.span()):
            continue
        if any(int(part) > 255 for part in match.groups()):
            continue
        if _ipv4_doc(match.groups()):
            continue
        hits.append(f"IP address (line {_line_no(body, match.start())})")
    for match in _IPV6_RE.finditer(body):
        if _inside_email(match.span()):
            continue
        groups = _ipv6_groups(match.group(0))
        if groups is None:
            continue
        if _ipv6_doc(groups):
            continue
        hits.append(f"IP address (line {_line_no(body, match.start())})")
    for match in _HOST_RE.finditer(body):
        if _inside_email(match.span()):
            continue
        hits.append(f"host name (line {_line_no(body, match.start())})")
    # Handles read outside fenced blocks and inline code spans (one
    # line at a time, so the reported line numbers stay true): a
    # decorator in pasted code is not a mention. `prose` owns the
    # fence parsing (one fact, one place) through its public line
    # reader; each outside line rides through its public
    # outside-code reader for the inline-span strip.
    for lineno, (line, outside) in enumerate(prose.split_outside_fences(body), start=1):
        if not outside:
            continue
        text = prose.body_text_outside_code(line)
        email_spans = [
            match.span() for match in _EMAIL_RE.finditer(text) if not _email_generic(match.group(0))
        ]
        for match in _HANDLE_RE.finditer(text):
            if any(start <= match.start() and match.end() <= end for start, end in email_spans):
                continue
            if owner and match.group(1).lower() == owner.lower():
                continue
            hits.append(f"account handle (line {lineno})")
    for match in _QUOTA_RE.finditer(body):
        hits.append(f"quota percentage (line {_line_no(body, match.start())})")
    if not hits:
        return None
    return Finding(
        "R1",
        "possible private data: " + "; ".join(dict.fromkeys(hits)),
        "remove the private data before filing; the repository is public"
        " (see docs/ticketing.md R1)",
    )


#: A bare `#N` ref: no `repo#` or `owner/repo#` qualifier in front, no
#: second `#` or `&` (headings and entities never count). Read over the
#: text outside fenced code and inline code, the way the link parsers
#: read it, so quoting a ref never flags it.
_BARE_REF_RE = re.compile(r"(?<![\w/#&])#(\d+)\b")


def bare_refs(body) -> tuple[int, ...]:
    """Bare `#N` numbers in first-seen order, outside code spans. Pure."""
    return tuple(
        dict.fromkeys(
            int(match.group(1))
            for match in _BARE_REF_RE.finditer(prose.body_text_outside_code(body or ""))
        )
    )


def kind_of(tracker, repo, number) -> str | None:
    """`"issue"`, `"pr"` or None (proven missing) for one bare ref. Pure lookup.

    Only `TrackerNotFound` reads as missing: any other `TrackerError`
    (a transport failure, a rate limit, an unusable answer) propagates
    to the verb, which exits 3 instead of printing a traceback. Any
    other kind reads as an issue: only pulls link differently.
    """
    try:
        item = tracker.item(repo, number)
    except iface.TrackerNotFound:
        return None
    return "pr" if getattr(item, "kind", "issue") == "pr" else "issue"


def check_r2(body, *, repo, tracker) -> Finding | None:
    """The R2 bare-ref finding, or None when every bare ref names an issue.

    A bare `#N` resolving to a pull request must read `PR N` instead
    (it was once taken for an issue dependency); a bare `#N` naming
    nothing is flagged too. Qualified `owner/repo#N` refs are never
    bare, so they never count.
    """
    parts = []
    for number in bare_refs(body):
        kind = kind_of(tracker, repo, number)
        if kind == "pr":
            parts.append(f"#{number} names a pull request, not an issue; write 'PR {number}'")
        elif kind is None:
            parts.append(f"#{number} names nothing on {repo}; no such issue or pull request")
    if not parts:
        return None
    return Finding(
        "R2",
        "; ".join(parts),
        "write pull requests as 'PR N' and check that every #N exists (see docs/ticketing.md R2)",
    )


#: A dependency-wording keyword. Every `#N` on the same line after one
#: of these keywords is listed, so `Blocked by #1 and #2` names both
#: refs, never just the first.
_WORDING_KEY_RE = re.compile(r"(?i)\b(depends on|blocked by|blocks|after|requires)\b")

#: A ticket ref on a wording line: an optional qualifier plus `#N`.
#: Over-qualified shapes such as `a/b/c` ride through as written, so
#: the wording compares the same ref the gate reads through
#: `gh.depends_on`. A leading `/` carries no qualifier (`/#2` reads
#: as a bare `#2`), matching the declaration compare below.
_LINE_REF_RE = re.compile(r"(?:([\w.-]+(?:/[\w.-]+)*))?#(\d+)\b")


def _declared_refs(body) -> set[tuple[str | None, int]]:
    """Every `Depends on` ref as a `(qualifier, number)` pair. Pure.

    Read through `gh.depends_on`, the same resolver the gate reads
    (one fact, one place): bare `#N` pairs with None, a qualified
    ref with its qualifier, each as written.
    """
    refs = set()
    for ref in gh.depends_on(body or ""):
        qualifier, _, number = ref.rpartition("#")
        refs.add((qualifier or None, int(number)))
    return refs


def _r3_parts(body) -> list[tuple[str, bool]]:
    """Every dependency wording as `(text, declares)`. Pure.

    `declares` is True for a proper `Depends on` line (checked against
    `gh.depends_on`, the same resolver the gate reads) and False for
    any other wording, which reads like a dependency but creates none.
    The finding and the doctor row both read this, never the prose.
    """
    declared = _declared_refs(body)
    parts = []
    for line in (body or "").splitlines():
        wordings = list(_WORDING_KEY_RE.finditer(line))
        if not wordings:
            continue
        for match in _LINE_REF_RE.finditer(line):
            word = None
            for wording in wordings:
                if wording.end() <= match.start():
                    word = wording.group(1)
                else:
                    break
            if word is None:
                continue
            qualifier, number = match.group(1), match.group(2)
            if word.lower() == "depends on" and (qualifier or None, int(number)) in declared:
                parts.append(
                    (f"'{word} #{number}' declares a dependency; confirm it is real", True)
                )
            else:
                parts.append(
                    (
                        f"'{word} #{number}' reads like a dependency but creates none;"
                        " use a 'Depends on: ...' line or reword it",
                        False,
                    )
                )
    return list(dict.fromkeys(parts))


def check_r3(body) -> Finding | None:
    """The R3 dependency-wording finding, or None when the body names none.

    Every wording is listed so the author confirms the dependency is
    real. Only a `Depends on` line creates a dependency (checked
    against `gh.depends_on`, the same resolver the gate reads), so any
    other wording is named as creating none.
    """
    parts = _r3_parts(body)
    if not parts:
        return None
    return Finding(
        "R3",
        "; ".join(text for text, _ in parts),
        "keep only real dependencies, each on its own 'Depends on: ...' line"
        " (see docs/ticketing.md R3)",
    )


def r3_has_undeclared(body) -> bool:
    """Whether R3 lists a wording that creates no dependency. Pure.

    The doctor row reads this, so a ticket whose wordings are all
    proper `Depends on` declarations never flags: only prose that
    creates nothing actionable stays. Structured, never matched on
    the finding's English detail.
    """
    return any(not declares for _, declares in _r3_parts(body))


#: Acceptance: any line naming it, outside fenced code and inline code
#: (read through `prose.body_text_outside_code`, like the marker scan).
#: Markers: words that say the work is not done yet.
_ACCEPT_RE = re.compile(r"(?i)\bacceptance\b")
_MARKER_RE = re.compile(r"(?i)\b(todo|fixme|xxx|hack|tbd|wip)\b")


def check_r4(body) -> Finding | None:
    """The R4 acceptance finding, or None when criteria exist and no work is open.

    Acceptance and markers both read the text outside fenced code and
    inline code (markers one line at a time so the line numbers stay
    true): a pasted snippet is neither criteria nor unfinished work.
    """
    parts = []
    if not _ACCEPT_RE.search(prose.body_text_outside_code(body or "")):
        parts.append("no acceptance criteria found (add an '## Acceptance' section)")
    markers = []
    for lineno, (line, outside) in enumerate(prose.split_outside_fences(body or ""), start=1):
        if not outside:
            continue
        for match in _MARKER_RE.finditer(prose.body_text_outside_code(line)):
            markers.append(f"{match.group(1).upper()} (line {lineno})")
    if markers:
        parts.append("unfinished-work markers: " + "; ".join(dict.fromkeys(markers)))
    if not parts:
        return None
    return Finding(
        "R4",
        "; ".join(parts),
        "add an '## Acceptance' section and finish or remove the marked work"
        " (see docs/ticketing.md R4)",
    )


def check_r5(*, labels=(), priority="", milestone=None) -> Finding | None:
    """The R5 pickup finding, or None when type, priority and milestone are present.

    `labels` carries the issue labels (the type reads as a `bug` or
    `enhancement` label), `priority` the adapter-derived priority (the
    one derivation, never re-derived here) and `milestone` its title or
    None. The finding names each missing piece: the loop ignores a
    ticket without them, with no message to the author.
    """
    missing = []
    if not any(label in TICKET_TYPES for label in labels or ()):
        missing.append("missing type (needs a 'bug' or 'enhancement' label)")
    if not priority:
        missing.append("missing priority (needs a 'priority:*' label)")
    if not milestone:
        missing.append("missing milestone (add one)")
    if not missing:
        return None
    return Finding(
        "R5",
        "; ".join(missing),
        "add the missing labels and milestone; the loop ignores tickets without them"
        " (see docs/ticketing.md R5)",
    )


#: The old term for the maintainer: the article `the` or `a` directly
#: followed by the word `human`. A trailing `readable`, `view` or
#: `factor` never counts (`human-readable` output and the printed
#: `human view` name no person). Reads the text outside fenced code
#: and inline code, the way the marker scan reads it, so quoting the
#: term never flags it.
_HUMAN_RE = re.compile(r"(?i)\b(the|a)\s+human\b(?![\s-]+(?:readable|view|factor)\b)")


def check_r6(body) -> Finding | None:
    """The R6 old-term finding, or None when the body names no person as human.

    Every `the human` or `a human` is listed with its line number: the
    person who owns the project is the maintainer, never the human.
    """
    hits = []
    for lineno, (line, outside) in enumerate(prose.split_outside_fences(body or ""), start=1):
        if not outside:
            continue
        for match in _HUMAN_RE.finditer(prose.body_text_outside_code(line)):
            hits.append(f"`{match.group(0)}` (line {lineno})")
    if not hits:
        return None
    return Finding(
        "R6",
        "old term for the maintainer: "
        + "; ".join(dict.fromkeys(hits))
        + "; write `the maintainer`",
        "call the person the maintainer, never the human (see docs/ticketing.md R6)",
    )


def lint(
    body,
    *,
    repo="",
    labels=(),
    priority="",
    milestone=None,
    tracker=None,
    rules=RULES,
) -> list[Finding]:
    """Every selected rule's finding over one ticket body, in rule order. Pure.

    `body` is the draft or issue text; `repo` its `owner/name`;
    `labels`, `priority` and `milestone` its pickup metadata (R5);
    `tracker` the issue lookup R2 resolves bare refs through (None
    skips R2, as does an empty `repo`); `rules` selects the subset to
    run (the doctor row passes `("R2", "R3", "R5")`). A lookup failure
    other than `TrackerNotFound` propagates to the caller (the verb
    exits 3); only a proven miss reads as missing.
    """
    selected = set(rules or ())
    text = body if isinstance(body, str) else ""
    owner = repo.split("/")[0] if "/" in repo else ""
    found = []
    if "R1" in selected:
        hit = check_r1(text, owner=owner)
        if hit is not None:
            found.append(hit)
    if "R2" in selected and repo and tracker is not None:
        hit = check_r2(text, repo=repo, tracker=tracker)
        if hit is not None:
            found.append(hit)
    if "R3" in selected:
        hit = check_r3(text)
        if hit is not None:
            found.append(hit)
    if "R4" in selected:
        hit = check_r4(text)
        if hit is not None:
            found.append(hit)
    if "R5" in selected:
        hit = check_r5(labels=labels, priority=priority, milestone=milestone)
        if hit is not None:
            found.append(hit)
    if "R6" in selected:
        hit = check_r6(text)
        if hit is not None:
            found.append(hit)
    return found


class _KindsTracker:
    """A tracker over a plain `{(repo, number): kind}` map.

    Missing entries raise `TrackerNotFound`: the map is the whole
    known world (the doctor row builds it from the store), so an
    absent key is proven missing, never unreachable.
    """

    def __init__(self, kinds):
        self._kinds = dict(kinds or {})

    def item(self, repo, number):
        kind = self._kinds.get((repo, number))
        if kind is None:
            raise iface.TrackerNotFound(f"missing {repo}#{number}")
        return SimpleNamespace(kind=kind)


def kinds_tracker(kinds):
    """A tracker object resolving kinds from a plain map, for `lint`."""
    return _KindsTracker(kinds)


def _repo_ok(repo):
    """Whether `repo` is usable `owner/name`, else an error line."""
    parts = (repo or "").split("/")
    if len(parts) != 2 or not all(part.strip() for part in parts):
        return f"korapy ticket lint: --repo must be owner/name, not {repo!r}"
    return ""


def _production_tracker():
    """The live labels tracker. Only the CLI builds it; tests pass a fake."""
    from korapy import trackers

    return trackers.production_tracker()


def _read_file(path):
    """The draft text, or an error line when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read(), ""
    except (OSError, UnicodeDecodeError) as err:
        reason = getattr(err, "strerror", None) or str(err)
        return "", f"korapy ticket lint: cannot read draft file {path}: {reason}"


def _unreachable(subject, err) -> int:
    """The exit for a tracker transport failure: one line, never a traceback."""
    print(f"korapy ticket lint: cannot reach the tracker for {subject}: {err}", file=sys.stderr)
    return TRACKER


def cmd_lint(args: argparse.Namespace, *, tracker=None) -> int:
    """Run the verb. Exit 0 clean, 1 findings, 3 tracker unreachable, 4 usage error."""
    repo = args.repo or ""
    if args.target.isdigit():
        number = int(args.target)
        problem = (
            _repo_ok(repo)
            if repo
            else "korapy ticket lint: an issue number needs --repo owner/name"
        )
        if problem:
            print(problem, file=sys.stderr)
            return USAGE
        if number < 1:
            print(f"korapy ticket lint: bad issue number {args.target!r}", file=sys.stderr)
            return USAGE
        tracker = tracker if tracker is not None else _production_tracker()
        try:
            item = tracker.item(repo, number)
        except iface.TrackerNotFound as err:
            print(f"korapy ticket lint: cannot read {repo}#{number}: {err}", file=sys.stderr)
            return USAGE
        except Exception as err:  # noqa: BLE001 - a transport failure reads as unreachable
            return _unreachable(f"{repo}#{number}", err)
        extra = item.extra if isinstance(getattr(item, "extra", None), dict) else {}
        try:
            findings = lint(
                item.body,
                repo=repo,
                labels=tuple(getattr(item, "labels", None) or ()),
                priority=getattr(item, "priority", "") or "",
                milestone=ordering.milestone_title(extra),
                tracker=tracker,
            )
        except Exception as err:  # noqa: BLE001 - a transport failure reads as unreachable
            return _unreachable(f"{repo}#{number}", err)
        subject = f"{repo}#{number}"
    else:
        if repo:
            problem = _repo_ok(repo)
            if problem:
                print(problem, file=sys.stderr)
                return USAGE
        body, problem = _read_file(args.target)
        if problem:
            print(problem, file=sys.stderr)
            return USAGE
        # A draft file carries no labels or milestone, so R5 has nothing
        # to read; R2 needs the repo to resolve against.
        rules = ["R1", "R3", "R4", "R6"] + (["R2"] if repo else [])
        if "R2" in rules and tracker is None:
            tracker = _production_tracker()
        try:
            findings = lint(body, repo=repo, tracker=tracker, rules=rules)
        except Exception as err:  # noqa: BLE001 - a transport failure reads as unreachable
            return _unreachable(args.target, err)
        subject = args.target
    if args.json:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "target": subject,
                    "repo": repo,
                    "findings": [
                        {
                            "rule": finding.rule,
                            "name": RULE_NAMES[finding.rule],
                            "detail": finding.detail,
                            "fix": finding.fix,
                        }
                        for finding in findings
                    ],
                },
                indent=2,
                sort_keys=True,
            )
        )
        return FINDINGS if findings else OK
    for finding in findings:
        print(f"{finding.rule} {RULE_NAMES[finding.rule]}: {finding.detail}")
        print(f"  fix: {finding.fix}")
    return FINDINGS if findings else OK


def add_parser(sub) -> None:
    """Register `ticket` and its `lint` verb on the top-level subparsers."""
    ticket = sub.add_parser(
        "ticket",
        help="ticket drafts and issues: lint them against the ticketing rules",
    )
    verbs = ticket.add_subparsers(dest="ticket_verb", required=True)
    p = verbs.add_parser("lint", help="lint a ticket draft or issue against the ticketing rules")
    p.add_argument("target", help="draft body file, or an issue number (needs --repo)")
    p.add_argument("--repo", default=None, help="the tracker repository as owner/name")
    p.add_argument("--json", action="store_true", help="print the findings as JSON")
    p.set_defaults(func=cmd_lint)
