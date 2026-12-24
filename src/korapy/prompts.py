"""Built-in role prompts, their overrides, and ejection.

Each role (worker, reviewer, triage, research, coordinator) has a
built-in template packaged under ``korapy/prompts/``. Placeholders
are ``{name}``; the allowed set is fixed, and a literal brace is
written ``{{`` / ``}}``. Rendering is strict: an unknown
placeholder, or a known one with no value, is a ``PromptsError``.

An override replaces the built-in for one role. The first that exists
wins: the ``prompts.<role>`` setting (a path, relative to the ops root),
then ``<ops_root>/.korapy/prompts/<role>.md``, then the built-in. An
override is validated with the same placeholder rule.

The role-aware session leaves live here too (`Session`,
`ticket_sessions`, `newest_session`, `leaf_ticket`): they read the
role from the session dirs `korapy.paths` resolves, so this module
imports `korapy.paths` and `paths` imports nothing back.
"""

import hashlib
import os
import re
from importlib import resources
from typing import NamedTuple

from korapy import paths, settings

#: The role that writes a ticket's change, as launches record it and every
#: reader compares it. This is the one owner of the spelling, as
#: `reviewrecord.REVIEWER_ROLE` is for the reviewer: a reader asking "is
#: this a worker?" uses this name, never its own literal and never
#: `DEFAULT_ROLE`.
WORKER_ROLE = "worker"

#: The roles with a built-in template. Anything else is a PromptsError.
ROLES = (WORKER_ROLE, "reviewer", "triage", "research", "coordinator")

#: The role a launch without `--role` runs as, and the role resume and
#: tail assume unless told otherwise. One name, one place: session
#: resolution, launch allocation and the CLI default all read this. It
#: answers "which role when none is named?"; that this is the worker is
#: a choice, so the two names stay apart even while the values agree.
DEFAULT_ROLE = WORKER_ROLE

#: The only placeholders a template may use.
ALLOWED = frozenset(
    {
        "issue",
        "title",
        "branch",
        "worktree",
        "scratch",
        "checks.test",
        "overlay",
        "project_agents_md",
    }
)

#: Appended by `korapy.launch` to every prompt it starts, whatever the
#: role or prompt file. It names the registry id, the heartbeat, and
#: done, so every launched agent stays live in the registry while its
#: unit runs. One template, not a copy in each role file.
HEARTBEAT = """## Registry heartbeat

Your unit is registered in the host agent registry under the id in
`$KORAPY_AGENT_ID`, set in your environment. About every five minutes,
run:

```
korapy agent heartbeat "$KORAPY_AGENT_ID" --note "what you are doing now"
```

so the host keeps listing you as live. When your work is done, run
`korapy agent done "$KORAPY_AGENT_ID"` once, before you write your summary."""


def with_heartbeat(text):
    """`text` with the registry heartbeat instructions appended."""
    return text.rstrip() + "\n\n" + HEARTBEAT + "\n"


def review_record_command(repo, number, commit, author):
    """The exact `korapy review record` command a reviewer runs.

    One builder, one place: the reviewer prompt template, the loop's
    reprompt message and the takeoff fix hint all carry this string
    (the hint appends `--reviewer <reviewer-id>`, pinned by its own
    agreement test), so the verdict spelling cannot drift from
    :data:`korapy.reviewrecord.VERDICTS` again. `repo`, `number`,
    `commit` and `author` render verbatim: callers pass placeholders
    (`<change-author>`) or pinned values.
    """
    from korapy import reviewrecord

    verdicts = "<" + "|".join(reviewrecord.VERDICTS) + ">"
    return (
        f"korapy review record {repo} {number} --commit {commit} "
        f"--verdict {verdicts} --author {author}"
    )


def _finding_parts(entry):
    """Normalized severity, location and text for a dict finding. Pure.

    One resolver for the dict normalization: both rendering and the
    blank check read through here, so the strip and non-string rules
    cannot drift apart. Severity alone never counts as content.
    """
    severity = entry.get("severity")
    severity = str(severity).strip() if isinstance(severity, str) else ""
    location = entry.get("location")
    location = str(location).strip() if isinstance(location, str) else ""
    text = entry.get("text")
    text = str(text).strip() if isinstance(text, str) else ""
    return severity, location, text


def _is_blank_finding(entry) -> bool:
    """Whether a sequence finding carries nothing to say. Pure.

    One resolver for blankness: the send-back loop skips exactly
    these. None (JSON null) is blank, a blank string is blank, and a
    dict with neither location nor text is blank.
    """
    if entry is None:
        return True
    if isinstance(entry, str):
        return not entry.strip()
    if isinstance(entry, dict):
        _severity, location, text = _finding_parts(entry)
        return not location and not text
    return False


def _finding_line(entry) -> str:
    """One review finding as a send-back line. Pure.

    The line carries the severity and the location plus the text when
    the finding names them, so the worker sees what to fix. Anything
    unreadable reads as written, never refused: findings are
    reviewer-written JSON, so a terse entry still resumes with
    whatever it said instead of failing the row. None never reaches
    here: the send-back loop treats it as blank.
    """
    if not isinstance(entry, dict):
        return f"- {entry}"
    severity, location, text = _finding_parts(entry)
    head = f"[{severity or 'note'}]"
    if location and text:
        return f"- {head} {location}: {text}"
    if location:
        return f"- {head} {location}"
    if text:
        return f"- {head} {text}"
    return f"- {head}"


def sendback_message(
    repo,
    number,
    *,
    verdict="",
    findings=(),
    failing_checks=(),
    refusal_cause="",
    decision_text="",
) -> str:
    """The message a fix-round resume carries into the worker session. Pure.

    One renderer beside `review_record_command`: the verdict plus the
    finding lines (severities and locations), so the worker sees what
    to fix without re-reading the record. A red-CI send-back carries
    the failing check names instead of the whole log; a
    decision-cleared send-back after a refused merge carries the
    recorded refusal cause plus the clearing decision text, so a
    still-approving record with green checks never resumes the worker
    with empty instructions. Raises ValueError when there is nothing
    to say, so the pass never resumes a worker with empty
    instructions.
    """
    if isinstance(findings, str):
        findings = (findings,) if findings.strip() else ()
    if isinstance(findings, dict) and findings:
        findings = (findings,)
    if isinstance(failing_checks, str):
        failing_checks = (failing_checks,)
    lines = [f"{repo}#{number}: the loop ordered a fix round. Address every item, then finish."]
    verdict = str(verdict or "").strip()
    if verdict:
        lines.append(f"Review verdict: {verdict}.")
    for entry in findings or ():
        if _is_blank_finding(entry):
            continue
        lines.append(_finding_line(entry))
    names = [str(name).strip() for name in (failing_checks or ()) if str(name).strip()]
    if names:
        lines.append("Failing checks:")
        lines.extend(f"- {name}" for name in names)
    cause = str(refusal_cause or "").strip()
    if cause:
        lines.append(f"The merge was refused: {cause}.")
    decision = str(decision_text or "").strip()
    if decision:
        lines.append(f"Maintainer decision: {decision}.")
    if len(lines) == 1:
        raise ValueError(
            f"{repo}#{number}: a fix-round resume needs a verdict, a finding, a failing check, a refusal cause or a decision"
        )
    return "\n".join(lines)


#: The ejected override directory inside the ops root.
PROMPTS_DIR = os.path.join(".korapy", "prompts")

#: The hash marker eject writes as the override's first line.
MARKER_PREFIX = "<!-- korapy-prompt sha256:"
MARKER_SUFFIX = "-->"

settings.register(
    "prompts.worker", str, "", "override file for the worker prompt (relative to the ops root)"
)
settings.register(
    "prompts.reviewer",
    str,
    "",
    "override file for the reviewer prompt (relative to the ops root)",
)
settings.register(
    "prompts.triage", str, "", "override file for the triage prompt (relative to the ops root)"
)
settings.register(
    "prompts.research",
    str,
    "",
    "override file for the research prompt (relative to the ops root)",
)
settings.register(
    "prompts.coordinator",
    str,
    "",
    "override file for the coordinator prompt (relative to the ops root)",
)


class PromptsError(ValueError):
    """An unknown role, a bad placeholder, or an unusable override (exit 4)."""

    exit_code = 4


def _check_role(role):
    """The role, or a PromptsError naming what was asked for."""
    if role not in ROLES:
        raise PromptsError(f"unknown role {role!r}: expected one of {', '.join(ROLES)}")
    return role


def _builtin_text(role):
    """The packaged template for `role`. Tests patch this to move the built-in."""
    try:
        return resources.files("korapy").joinpath(f"prompts/{role}.md").read_text("utf-8")
    except OSError as err:
        raise PromptsError(f"{role}: cannot read the built-in template: {err}") from None


def _scan(text):
    """Placeholder names in `text`, in order. ``{{`` and ``}}`` are escapes."""
    names = []
    i = 0
    while i < len(text):
        char = text[i]
        if char == "{":
            if text.startswith("{{", i):
                i += 2
                continue
            end = text.find("}", i + 1)
            if end < 0:
                break
            names.append(text[i + 1 : end])
            i = end + 1
        elif char == "}":
            i += 2 if text.startswith("}}", i) else 1
        else:
            i += 1
    return names


def known_placeholders(text):
    """The placeholder names in `text`. A pure scan, escapes excluded."""
    return set(_scan(text))


def _check_names(text, role):
    """The unknown-placeholder rule: every name in `text` must be allowed."""
    for name in _scan(text):
        if name not in ALLOWED:
            raise PromptsError(f"{role}: unknown placeholder {{{name}}}")


def _override_path(resolved, role, ops_root):
    """The setting's override path for `role`, or None when unset."""
    configured = resolved[f"prompts.{role}"]
    if not configured:
        return None
    if not isinstance(configured, str):
        raise PromptsError(f"{role}: prompts.{role} must be a path, not {configured!r}")
    if os.path.isabs(configured):
        return os.path.normpath(configured)
    if ops_root:
        return os.path.normpath(os.path.join(ops_root, configured))
    return os.path.normpath(os.path.abspath(configured))


def ejected_path(role, ops_root):
    """Where the ejected override for `role` lives. The ops root is required."""
    if not ops_root:
        raise PromptsError(f"cannot eject {role} without an ops root")
    return os.path.join(ops_root, PROMPTS_DIR, f"{role}.md")


def effective(role, ops_root=None):
    """The template for `role` and where it came from: setting, file or builtin.

    A setting that names a missing or unreadable file is a PromptsError.
    Placeholder validation happens in `render` and `check`, not here.
    """
    _check_role(role)
    resolved = settings.load(root=ops_root)
    override = _override_path(resolved, role, ops_root)
    if override is not None:
        try:
            with open(override, encoding="utf-8") as handle:
                return handle.read(), "setting"
        except OSError as err:
            raise PromptsError(f"{role}: cannot read the prompts override: {err}") from None
    if ops_root:
        path = ejected_path(role, ops_root)
        if os.path.lexists(path):
            try:
                with open(path, encoding="utf-8") as handle:
                    return handle.read(), "file"
            except OSError as err:
                raise PromptsError(f"{role}: cannot read the prompts override: {err}") from None
    return _builtin_text(role), "builtin"


def render(role, values, *, ops_root=None):
    """The effective template for `role` with every placeholder filled.

    A placeholder outside the allowed set, or an allowed one with no
    value, is a PromptsError naming the placeholder and the role. Extra
    values are fine.
    """
    _check_role(role)
    text, _ = effective(role, ops_root)
    _check_names(text, role)
    out = []
    i = 0
    while i < len(text):
        char = text[i]
        if text.startswith("{{", i) or text.startswith("}}", i):
            out.append(text[i])
            i += 2
            continue
        if char == "{":
            end = text.find("}", i + 1)
            if end >= 0:
                name = text[i + 1 : end]
                if name not in values:
                    raise PromptsError(f"{role}: no value for placeholder {{{name}}}")
                out.append(str(values[name]))
                i = end + 1
                continue
        out.append(char)
        i += 1
    return "".join(out)


def _marker(text):
    return f"{MARKER_PREFIX}{hashlib.sha256(text.encode('utf-8')).hexdigest()} {MARKER_SUFFIX}"


def eject(role, ops_root, *, force=False):
    """Copy the built-in template to the ejected path, with its hash first.

    Refuses to overwrite an existing file without `force`. Returns the path.
    """
    _check_role(role)
    path = ejected_path(role, ops_root)
    if os.path.exists(path) and not force:
        raise PromptsError(f"{path} exists: pass force to overwrite it")
    builtin = _builtin_text(role)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(_marker(builtin) + "\n" + builtin)
    except OSError as err:
        raise PromptsError(f"{role}: cannot write the ejected prompt: {err}") from None
    return path


def _recorded(path):
    """The hash the ejected file records, or None when the marker is missing."""
    try:
        with open(path, encoding="utf-8") as handle:
            first = handle.readline().rstrip("\n")
    except OSError as err:
        raise PromptsError(f"cannot read the ejected prompt: {err}") from None
    if not first.startswith(MARKER_PREFIX) or not first.endswith(MARKER_SUFFIX):
        return None
    return first[len(MARKER_PREFIX) : -len(MARKER_SUFFIX)].strip()


def stale(role, ops_root):
    """True when the ejected file's hash differs from the current built-in.

    None when the role is not ejected or the marker is missing.
    """
    _check_role(role)
    if not ops_root:
        return None
    path = ejected_path(role, ops_root)
    if not os.path.isfile(path):
        return None
    recorded = _recorded(path)
    if recorded is None:
        return None
    current = hashlib.sha256(_builtin_text(role).encode("utf-8")).hexdigest()
    return recorded != current


class CheckResult:
    """What `check` found: invalid overrides by role, and stale ejections."""

    def __init__(self, invalid=None, stale_roles=None):
        self.invalid = dict(invalid or {})
        self.stale = list(stale_roles or [])

    @property
    def clean(self):
        """True when every override is valid and nothing is stale."""
        return not self.invalid and not self.stale


def check(ops_root=None):
    """Validate every override's placeholders and report stale ejections.

    An unreadable override raises PromptsError: the configuration itself
    is broken. A bad placeholder is collected under `invalid`.
    """
    invalid = {}
    stale_roles = []
    for role in ROLES:
        text, _ = effective(role, ops_root)
        try:
            _check_names(text, role)
        except PromptsError as err:
            invalid[role] = str(err)
            continue
        if stale(role, ops_root):
            stale_roles.append(role)
    return CheckResult(invalid, stale_roles)


class Session(NamedTuple):
    """One leaf session of a ticket: its directory, role and generation.

    A legacy single-directory session reads as generation 0, its role
    from the role record or worker.
    """

    path: str
    role: str
    gen: int


#: One role generation below a ticket root: `<role>-<gen>`.
_ROLE_SESSION_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*-[0-9]+")


def leaf_ticket(path):
    """`(repo, number)` the session leaf at `path` belongs to, else None.

    A `<ticket>/<role>-<gen>` leaf belongs to its parent ticket; a
    legacy leaf is its own ticket root. Hygiene re-verifies the proof
    against this ticket just before deleting. The parent parse wins only
    when the base cannot name a ticket dir itself, or names a known role
    (a genuine leaf): otherwise a sessions root whose own basename parses
    as `<repo>-<m>` would steal a legacy candidate for the parent's
    ticket.
    """
    base = os.path.basename(path)
    parent = os.path.basename(os.path.dirname(path))
    if _ROLE_SESSION_RE.fullmatch(base):
        parent_ticket = paths.parse_ticket_dirname(parent)
        if parent_ticket is not None and (
            paths.parse_ticket_dirname(base) is None or base.rpartition("-")[0] in ROLES
        ):
            return parent_ticket
    return paths.parse_ticket_dirname(base)


def _legacy_session(ticket):
    """Whether the ticket root itself holds a legacy session.

    Any direct child file proves it: every launch writes `prompt.md`
    there, and hygiene seeds `activity.jsonl`. An empty root reads as
    an empty legacy session: there is nothing to lose, so the usual
    proof still reclaims it. A root holding only role leaves and the
    reviews dir is not one.
    """
    try:
        names = os.listdir(ticket)
    except OSError:
        return False
    if not names:
        return True
    return any(os.path.isfile(os.path.join(ticket, name)) for name in names)


def _legacy_role(ticket, *, on_error="strict"):
    """The role a legacy ticket root was launched with.

    Missing reads as worker, the worker behaviour. `on_error` decides
    what a damaged record does: "strict" raises a usage error (resume
    and tail fail closed: resuming a reviewer with write access, or a
    worker read-only, must be impossible), "lenient" keeps the record
    as-is, worker when it is missing or empty (stop and listings union
    over every leaf they can prove; a damaged record must not hide a
    session's units). Anything else is a programmer error.
    """
    if on_error not in ("strict", "lenient"):
        raise ValueError(f"on_error must be 'strict' or 'lenient', not {on_error!r}")
    try:
        with open(os.path.join(ticket, "role"), encoding="utf-8") as handle:
            role = handle.read().strip()
    except FileNotFoundError:
        return DEFAULT_ROLE
    except OSError as err:
        if on_error == "lenient":
            return DEFAULT_ROLE
        raise paths.PathError(f"cannot read the agent's role: {err}") from None
    if role not in ROLES:
        if on_error == "lenient":
            return role or DEFAULT_ROLE
        raise paths.PathError(f"unknown role {role!r}: expected one of {', '.join(ROLES)}")
    return role


def legacy_role_strict(ticket):
    """The role a legacy ticket root was launched with, or raise.

    The strict read of the one role record: a missing record reads as
    worker, while a damaged record raises a usage error. The peek's
    live-session pick uses this, so it agrees with `newest_session`
    on which legacy dir belongs to which role.
    """
    return _legacy_role(ticket, on_error="strict")


def _role_leaves(ticket):
    """`[Session]` for each generation dir holding a session, oldest first."""
    try:
        names = sorted(os.listdir(ticket))
    except OSError:
        return []
    found = []
    for name in names:
        if not _ROLE_SESSION_RE.fullmatch(name):
            continue
        role, _, gen = name.rpartition("-")
        path = os.path.join(ticket, name)
        if not os.path.isdir(path):
            continue
        if not os.path.isfile(os.path.join(path, "prompt.md")):
            continue
        found.append(Session(path, role, int(gen)))
    found.sort(key=lambda s: (s.gen, s.role))
    return found


def ticket_sessions(repo, number, env=None, root=None):
    """Every leaf session of one ticket, legacy first, then oldest first.

    The legacy single-directory session, when present, reads as
    generation 0 with its recorded role. One listing, one place: resume
    picks the newest of a role from it, stop and close-previous union
    over it, hygiene enumerates it.
    """
    ticket = paths.ticket_session_dir(repo, number, env=env, root=root)
    found = []
    if _legacy_session(ticket):
        found.append(Session(ticket, _legacy_role(ticket, on_error="lenient"), 0))
    return found + _role_leaves(ticket)


def newest_session(repo, number, role=None, env=None, root=None):
    """The newest session dir of one ticket and role, or None.

    A filter over `ticket_sessions`: `role` None reads as worker, the
    worker behaviour. A role generation dir wins over the legacy dir;
    the highest generation wins. The legacy dir matches only its
    recorded role, checked strictly, but only when the legacy dir is
    the selected leaf: an unreadable or unknown role record next to a
    healthy role leaf does not block that leaf. On the legacy dir the
    record is a usage error. The peek intentionally does not use this:
    it follows the most recently written activity file instead (see
    `peek._live_session`), so a resumed run writing outside the newest
    generation still reads live.
    """
    want = str(role or "") or DEFAULT_ROLE
    ticket = paths.ticket_session_dir(repo, number, env=env, root=root)
    best = None
    legacy = False
    for session in ticket_sessions(repo, number, env=env, root=root):
        if session.path == ticket:
            legacy = True
            continue
        if session.role == want and (best is None or session.gen > best.gen):
            best = session
    if best is not None:
        return best.path
    if not legacy:
        return None
    if legacy_role_strict(ticket) != want:
        return None
    return ticket
