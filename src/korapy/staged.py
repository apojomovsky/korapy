"""The pre-commit gate: a format check plus a textual scan of staged lines.

The hook used to run the whole suite on every commit; under load that is
ten to twenty minutes per commit, paid again for a docs-only change. The
full suite is the CI and takeoff gate now, not a per-commit gate, so the
hook proves only what is cheap at commit time:

- the project's format check on the staged Python files;
- a scan of the staged added lines for the mechanical rules that need no
  test run: em-dash characters, merge-conflict markers, the
  personal-data patterns the public tree forbids, and per-line ignores
  with no reason behind them;
- the personal-data patterns again, over the paths the change adds.

Pure core, thin shell: `scan_diff` decides over the diff text, `scan_paths`
over the added paths, `python_files` over staged names; `rangescan` and the
hook in `.githooks/pre-commit` supply them from git. Tests inject strings;
nothing here touches git, the network, or the tree.
"""

import re
from typing import NamedTuple, Optional

from korapy import addedlines, leakguard

#: The project's format check, kept in step with the Makefile `lint`
#: target (`uv format --check ...`). The hook runs it; named here so the
#: agreement test pins the two together.
FORMAT_ARGV = ("uv", "format", "--check", "--preview-features", "format-command", "--")

#: The project's lint check, kept in step with the Makefile `lint`
#: target and the pre-commit hook (`uv run --locked ruff check ...`).
#: Named here so the agreement test pins the three together.
RUFF_ARGV = ("uv", "run", "--locked", "ruff", "check", "--")

#: Added-line rules the scan enforces, in report order.
RULE_EM_DASH = "em-dash"
RULE_CONFLICT = "conflict-marker"
RULE_PERSONAL = "personal-data"
RULE_NOQA = "bare-noqa"

#: Em-dash, written as an escape: the tree itself carries no em-dash.
EM_DASH = "\u2014"

#: A conflict marker left by a merge or a `git am`: the classic chevrons,
#: and a bare `=======` divider line.
CONFLICT_RES = (
    re.compile(r"^(<{7} |>{7} )"),
    re.compile(r"^={7}$"),
    re.compile(r"^\|{7} "),
)


class EmailSearch:
    """The email addresses in a text, in time linear in its length.

    A plain search tries every start inside a long run of word characters, and
    binary files are full of such runs. Only the start of a run can matter, or
    the place where the last address ended.
    """

    def __init__(self, local, least, domain):
        address = f"[{local}]{{{least},}}@{domain}"
        self._here = re.compile(address)
        self._next = re.compile(f"(?<![{local}]){address}")

    def find(self, text):
        """Each address, left to right: what `finditer` of the pattern gives."""
        end = 0
        while match := self._here.match(text, end) or self._next.search(text, end):
            yield match.group(0)
            end = match.end()


#: An email address, user at some domain. The allowlist below names the
#: domains the public tree may carry.
EMAIL = EmailSearch(r"\w.+-", 1, r"[\w-]+(?:\.[\w-]+)+")

#: An email address in a binary file. Chance bytes often read as a short one,
#: and a refused image has no fix, so there it takes ASCII, a local part of
#: three characters, a domain of two, and a whole top-level domain in one case.
BINARY_EMAIL = EmailSearch(
    "A-Za-z0-9_.+-",
    3,
    r"(?:[A-Za-z0-9-]+\.)*[A-Za-z0-9-]{2,}\.(?:[a-z]{2,}|[A-Z]{2,})(?![A-Za-z0-9])",
)

#: Domains an added line may mention: the documentation domains and the
#: project's own invalid domain for example addresses.
ALLOWED_DOMAINS = ("example.com", "example.net", "example.org", "korapy.invalid")

#: Exact service identities an added line may carry: the SSH user every
#: GitHub remote URL uses (`git@github.com:owner/name`). A public service
#: host, not personal data; anything else at the domain still hits.
ALLOWED_IDENTITIES = frozenset({"git@github.com"})

#: An IPv4 address with every octet in range. The allowlist below names
#: the ranges documentation may carry.
IPV4_RE = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")

#: An IPv4 address in a binary file: a whole dotted number, not four parts of a
#: longer one (an object identifier, a font table), which has no fix there.
BINARY_IPV4_RE = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\w|\.\d)")

#: Documentation ranges: loopback, the unspecified address, and the three
#: TEST-NET blocks reserved for examples.
ALLOWED_IPV4 = (
    ("127",),
    ("0", "0", "0", "0"),
    ("192", "0", "2"),
    ("198", "51", "100"),
    ("203", "0", "113"),
)

#: An absolute home directory: a leak of a user name, whatever follows it.
HOME_RE = re.compile(r"/(?:home|Users)/[^\s/:]+")

#: A per-line ignore marker: the hash plus the word, codes optional.
#: Ruff also allows a parenthesized file range after the codes, which
#: stays justified without a reason.
NOQA_RE = re.compile(r"#\s*noqa\b", re.IGNORECASE)

#: A justified ignore: codes plus a reason (``# noqa: TID251 - why``).
#: The reason is what the reviewer reads, so the dash needs text after
#: it; a bare code or a trailing dash with nothing behind it stays bare.
NOQA_JUSTIFIED_RE = re.compile(
    r"#\s*noqa\s*:\s*[A-Z][A-Z0-9]*(?:\s*,\s*[A-Z][A-Z0-9]*)*"
    r"(?:\s*\([^)]*\))?\s+-\s+\S",
    re.IGNORECASE,
)

#: Python files the format check covers, by suffix. The hook lists staged
#: names; anything else is not formatted and never blocked on formatting.
PYTHON_SUFFIX = ".py"


class Finding(NamedTuple):
    """A rule hit: where it is, which rule, and the offending excerpt.

    `line` is None when the hit is in the path itself.
    """

    path: str
    line: Optional[int]
    rule: str
    excerpt: str


def is_python(path):
    """True when the format check covers `path`: a Python file."""
    return (path or "").endswith(PYTHON_SUFFIX)


def python_files(paths):
    """The staged names the format check should run over, in order."""
    return [p for p in paths or () if is_python(p)]


def _email_allowed(address):
    if address.lower() in ALLOWED_IDENTITIES:
        return True
    domain = address.rsplit("@", 1)[-1].lower()
    return any(domain == allowed or domain.endswith("." + allowed) for allowed in ALLOWED_DOMAINS)


def _ipv4_allowed(octets):
    quad = tuple(octets)
    if quad[0] == "127":
        return True
    return any(quad[: len(prefix)] == tuple(prefix) for prefix in ALLOWED_IPV4[1:])


def personal_hits(text, email=EMAIL, ipv4=IPV4_RE):
    """The personal-data patterns in `text`: emails, IPs, home paths.

    Returns one short reason per hit. Allowlisted documentation values
    (example domains, loopback and TEST-NET addresses) never hit.
    """
    for reading in addedlines.readings(text):
        hits = _personal_hits(reading, email, ipv4)
        if hits:
            return hits
    return []


def _personal_hits(text, email, ipv4):
    hits = []
    for address in email.find(text):
        if not _email_allowed(address):
            hits.append(f"email address {address!r}")
    for match in ipv4.finditer(text):
        if not _ipv4_allowed(match.groups()):
            hits.append(f"IP address {match.group(0)!r}")
    for match in HOME_RE.finditer(text):
        hits.append(f"home path {match.group(0)!r}")
    return hits


def scan_line(text):
    """`(rule, excerpt)` hits for one added line, in report order."""
    if EM_DASH in text:
        return [(RULE_EM_DASH, "em-dash")]
    for expr in CONFLICT_RES:
        if expr.search(text):
            return [(RULE_CONFLICT, text.strip()[:40])]
    hits = personal_hits(text)
    if hits:
        return [(RULE_PERSONAL, hit) for hit in hits]
    return []


def bare_noqa(text):
    """Whether `text` carries a per-line ignore with no reason.

    A justified ignore names its codes and keeps a reason behind a
    dash, so the reviewer reads why the line is special. Anything else
    with the marker, a missing code or a missing reason alike, is bare.
    """
    if not NOQA_RE.search(text):
        return False
    return not NOQA_JUSTIFIED_RE.search(text)


def is_noqa_scope(path):
    """Whether the bare-ignore rule covers `path`: Python files only.

    Docs and configs mention ignores in prose; only a Python comment
    silences the checker, so only Python lines can carry a bare one.
    """
    return is_python(path or "")


def scan_binary(lines):
    """The personal data in the added lines of a binary file: one Finding per hit.

    The other rules are about prose and code; random bytes break them by chance.
    """
    found = []
    for path, lineno, text in lines:
        for hit in personal_hits(text, BINARY_EMAIL, BINARY_IPV4_RE):
            found.append(Finding(path, lineno, RULE_PERSONAL, hit))
    return found


def scan_lines(lines):
    """`scan_line` over `(path, line, text)` rows: one Finding per hit."""
    found = []
    for path, lineno, text in lines:
        for rule, excerpt in scan_line(text):
            found.append(Finding(path, lineno, rule, excerpt))
        if is_noqa_scope(path) and bare_noqa(text):
            excerpt = text.strip()[:40]
            found.append(Finding(path, lineno, RULE_NOQA, excerpt))
    return found


def scan_diff(diff):
    """The findings in a unified diff's added lines.

    Every added line under a file header counts. One with no header above it
    cannot be placed, so that fails the gate closed. A binary file is scanned
    for personal data only. Anything with no added lines (a pure rename, a
    mode change, a deletion) has nothing to scan here: `scan_paths` reads the
    paths.
    """
    found = []
    for lines in addedlines.added_files(diff or ""):
        if any(line.path is None for line in lines):
            return [Finding("", 0, RULE_CONFLICT, "unparsable diff: inspect the staged change")]
        found.extend(scan_binary(lines) if addedlines.is_binary(lines) else scan_lines(lines))
    return found


def scan_paths(paths):
    """The personal data in the paths a change adds: one Finding per hit.

    The other rules are about lines. A path starts at the root of the tree, so
    a home directory committed there counts like one further down.
    """
    return [
        Finding(leakguard.printable(path), None, RULE_PERSONAL, hit)
        for path in paths
        for hit in personal_hits(f"/{path}")
    ]


def format_report(findings, source="pre-commit"):
    """A report line per finding, starting with `source`; empty when the scan is clean."""
    return [
        f"{source}: {f'path {f.path}' if f.line is None else f'{f.path}:{f.line}'}: "
        f"{f.rule}: {f.excerpt}"
        for f in findings
    ]
