"""What needs the maintainer, and the one-sentence verdict, across projects.

The server decides, the browser draws: `build_section` maps the
snapshot's own rows to one item per thing only the maintainer can resolve,
plus a `verdict` with counts and one plain sentence for the Home
screen's loudest block. `gather` reads the board store for the decision
signals (the needs-decision label, the Options block) across every
registered project, never through a single-project root, so a server
with no project set still builds the section. A section that failed to
build stays in its own `{"error"}` body and never becomes an item: a
broken registry skips the agent kinds, a broken drive skips the
limit kind, a broken doctor record skips the doctor kind, and a failed
quota build is not reported at all.

Pure cores, thin seams: no subprocess, no network, no GitHub here; the
inputs are board store rows, snapshot agent and ticket rows, the drive
section, the recorded doctor checks and the holds section. Tests inject
canned rows at these names.
"""

import re as _re

from korapy import admission, drivestate, tracker
from korapy.tickets import STUCK_AFTER_S

#: The needs-you kinds, in display order. The one owner of the
#: vocabulary; the UI word table reads through here.
KINDS = ("decision", "agent-lost", "agent-failed", "stuck", "ci-failed", "limit-blocked", "doctor")

#: Drive skip codes that name a limit (spec 27, section 2): the daily
#: start cap, the provider allowance gate, and the admission verdicts.
#: Anything else a pass skips on (a missing row, a hold label, a
#: blocked dependency, an area lock) is not a limit. The admission
#: codes read through `admission`, the one owner of that vocabulary;
#: the drive's own codes read through `drivestate`, the one owner of
#: that vocabulary (re-exported as `drive.DAY_CAP_CODE` and
#: `drive.QUOTA_CODE` for pass readers).
LIMIT_CODES = frozenset(
    {
        drivestate.DAY_CAP_CODE,
        drivestate.QUOTA_CODE,
        admission.PROJECT_CEILING,
        admission.REPO_CAP,
        admission.TOTAL_FULL,
        admission.RESERVE,
    }
)

#: Every limit code in words, for the limit-blocked `why`.
LIMIT_WORDS = {
    drivestate.DAY_CAP_CODE: "the daily start cap",
    drivestate.QUOTA_CODE: "the provider allowance",
    admission.PROJECT_CEILING: "the project ceiling",
    admission.REPO_CAP: "the per-repo cap",
    admission.TOTAL_FULL: "the agent slots",
    admission.RESERVE: "the reserved agent slots",
}

#: A decision item for an unknown source never lists: only the label
#: and the Options block name a decision.
_DECISION_SOURCES = ("label", "options")

#: The needs-decision label, through `tracker`, the one owner of the name.
_NEEDS_DECISION = tracker.NEEDS_DECISION

#: At most 6 numbered lines per Options block: the decision
#: protocol in `AGENTS.md` writes at most 6, one marked recommended.
MAX_OPTIONS = 6

_OPTION_HEADER = _re.compile(r"^\s*options\s*:\s*$", _re.IGNORECASE)
_OPTION_LINE = _re.compile(r"^\s*(\d+)[.)]\s+(\S.*)$")
_RECOMMENDED = _re.compile(r"\(recommended\)", _re.IGNORECASE)

#: Control bytes plus the bidirectional override range: the same
#: ranges the web `cleanText` drops, so server text and displayed
#: text agree, and the TUI `clean` (which drops every control) agrees
#: on every control byte too.
_CLEAN_RE = _re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f\u202a-\u202e\u2066-\u2069\u200e\u200f]"
)


def clean_text(text):
    """`text` without control or bidirectional-override characters. Pure.

    The one cleaner for external strings this module parses: every
    option text goes through it, so hostile ticket text can never
    smuggle cursor or override bytes past the snapshot.
    """
    if not isinstance(text, str) or not text:
        return ""
    return _CLEAN_RE.sub("", text)


def _block_lines(text):
    """The lines after the first Options header up to the blank line.

    `(lines, started)`: `started` is whether any line read `Options:`
    (case-insensitive); `lines` are the non-blank lines that follow it
    up to the first blank line, like the decision protocol in `AGENTS.md`
    writes them. Non-option lines stay in the list so the parser can
    report each one instead of aborting the block on the first bad
    line. No header, or a header with no lines after it, reads
    `([], False)`, never a zero-option decision.
    """
    found = None
    for line in text.splitlines():
        if found is None:
            if _OPTION_HEADER.match(line):
                found = []
            continue
        if not line.strip():
            break
        found.append(line)
    if not found:
        return [], False
    return found, True


def parse_options(*texts):
    """One Options block as `(options, problems)`. Pure.

    The one parser for Options blocks: each decision item carries its
    result as `options`, a list of `{number, text, recommended}`. The
    texts scan in order (the ticket body, then its comments) and the
    first block yielding an option wins, so a block a maintainer
    posted as a comment counts when the body carries only a stale
    prose header. A started block yielding no option never wins: the
    scan moves on to the next text instead of losing the decision to
    a header with no options under it. `problems` accumulates across
    every scanned started block, so a stale body header still reports
    its lines beside the winning comment block's own reports; no
    block anywhere reads `([], [])`, while a started block with no
    option under it reads `([], problems)`. `text` is the option
    words with the `(recommended)` marker removed and control bytes
    stripped through `clean_text`; `number` is the written number.
    A line with no option text lists nothing and is reported, so one
    empty line can never ship an empty option. A repeated number
    lists nothing and is reported, so the first writing wins and a
    typo never ships two options numbered the same. At most
    `MAX_OPTIONS` options list: extras drop out and the drop is
    reported. The first `(recommended)` marker wins; each extra
    marker is reported.
    `problems` names each report; a clean block reads no problems.
    """
    seen = []
    for text in texts:
        if not isinstance(text, str) or not text:
            continue
        lines, started = _block_lines(text)
        if not started:
            continue
        options = []
        problems = []
        winners = 0
        valid = 0
        used = set()
        for index, line in enumerate(lines, 1):
            match = _OPTION_LINE.match(line)
            if match is None:
                problems.append(f"line {index} is not a numbered option; ignored")
                continue
            number = int(match.group(1))
            raw = match.group(2)
            words = clean_text(_RECOMMENDED.sub("", raw)).strip()
            if not words:
                problems.append(f"option {number} has no text; ignored")
                continue
            if number in used:
                problems.append(f"option {number} repeats an earlier number; ignored")
                continue
            used.add(number)
            valid += 1
            if valid > MAX_OPTIONS:
                continue
            recommended = bool(_RECOMMENDED.search(raw))
            if recommended:
                winners += 1
                if winners > 1:
                    problems.append(
                        f"option {number} is also marked recommended; the first marker wins"
                    )
                    recommended = False
            options.append(
                {
                    "number": number,
                    "text": words,
                    "recommended": recommended,
                }
            )
        dropped = valid - len(options)
        if dropped:
            word = "option" if dropped == 1 else "options"
            problems.append(f"{dropped} {word} past the first {MAX_OPTIONS} ignored")
        if options:
            return options, seen + problems
        seen.extend(problems)
    return [], seen


def format_span(seconds):
    """`seconds` as a short duration: `25 min`, `9 h`, `3 d`. Pure.

    A duration, not an age: no `ago` suffix (that is
    `quotacli.format_age`, the one owner of ages). Anything unreadable
    reads `unknown`, never a guess.
    """
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return "unknown"
    try:
        total = int(seconds)
    except (TypeError, ValueError, OverflowError):
        return "unknown"
    if total < 0:
        return "unknown"
    if total < 3600:
        return f"{max(1, total // 60)} min"
    if total < 48 * 3600:
        return f"{total // 3600} h"
    return f"{total // 86400} d"


def doctor_failing(doctor_view):
    """The failing doctor rows for the needs-you list. Pure.

    Only `fail` rows count; each carries its name, detail and fix
    text, with a missing part reading `unknown`. No reading, a broken
    reading or a wrong-shaped one reads `"unknown"`, never a
    reassuring empty list: a failed doctor read is not reported as a
    needs-you item, it is skipped. (Moved here from `dashboard`, which
    reads through this, so the two never disagree.)
    """
    if doctor_view is None or isinstance(doctor_view, Exception):
        return "unknown"
    if not isinstance(doctor_view, (list, tuple)):
        return "unknown"

    def _field(row, name):
        if isinstance(row, dict):
            value = row.get(name)
        else:
            value = getattr(row, name, None)
        return value if isinstance(value, str) and value else "unknown"

    failing = []
    for row in doctor_view:
        if not isinstance(row, dict) and not hasattr(row, "status"):
            continue
        status = row.get("status") if isinstance(row, dict) else getattr(row, "status", None)
        if status != "fail":
            continue
        failing.append(
            {
                "name": _field(row, "name"),
                "detail": _field(row, "detail"),
                "fix": _field(row, "fix"),
            }
        )
    return failing


def wait_words(ticket, reason):
    """The journal reason without its `ticket: ` prefix. Pure.

    The pass journals reasons as full sentences (`repo#41: day cap
    reached ...`); the item names the ticket separately, so the `why`
    carries only the words after the prefix. A missing or empty reason
    reads `unknown reason`, never a blank. (Moved here from
    `dashboard`, which reads through this, so the two never disagree.)
    """
    if not isinstance(reason, str) or not reason:
        return "unknown reason"
    prefix = f"{ticket}: "
    if reason.startswith(prefix):
        stripped = reason[len(prefix) :]
        return stripped if stripped else "unknown reason"
    return reason


def _is_number(value):
    """Whether `value` is epoch seconds (a bool never counts as one)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _ticket_key(repo, number):
    """Whether `(repo, number)` names a ticket row, for the joins."""
    return (
        isinstance(repo, str)
        and bool(repo)
        and not isinstance(number, bool)
        and isinstance(number, int)
    )


def _item_url(urls, repo, number):
    """The forge address for one ticket row, cleaned, else empty. Pure.

    `urls` maps `(repo, number)` to the tracker's address for the
    ticket, as `gather` carries it; the tracker adapter is the only
    code that knows the forge's URL shapes, and every external string
    here reads through `clean_text`. A row with no ticket, or no
    address on file, reads `""`, never a guess: the terminal shows
    and yanks the address only when the server sent one.
    """
    if not isinstance(urls, dict):
        return ""
    return clean_text(urls.get((repo, number)))


def _decision_items(decisions, urls=None):
    """The decision items from the gathered decision rows. Pure."""
    items = []
    if not isinstance(decisions, (list, tuple)):
        return items
    for entry in decisions:
        if not isinstance(entry, dict):
            continue
        repo = entry.get("repo")
        number = entry.get("number")
        if not _ticket_key(repo, number):
            continue
        source = entry.get("source")
        if source not in _DECISION_SOURCES:
            continue
        title = entry.get("title")
        title = title if isinstance(title, str) and title else "unknown"
        project = entry.get("project")
        project = project if isinstance(project, str) else None
        ref = f"{repo}#{number}"
        if source == "options":
            options = entry.get("options")
            if not isinstance(options, list) or not options:
                continue
            count = len(options)
            word = "option" if count == 1 else "options"
            rec = (
                ", one recommended"
                if any(
                    isinstance(option, dict) and option.get("recommended") is True
                    for option in options
                )
                else ""
            )
            why = f"An Options block asks for a decision: {count} {word}{rec}."
        else:
            if entry.get("revived") is True:
                why = "A stale maintainer answer needs attention again; the needs-decision label is gone."
            else:
                why = "The needs-decision label asks for a decision; the loop will not start it."
            options = []
        problems = entry.get("options_problems")
        if not isinstance(problems, list):
            problems = []
        raw_labels = entry.get("labels")
        labels = [str(label) for label in raw_labels] if isinstance(raw_labels, list) else []
        items.append(
            {
                "kind": "decision",
                "project": project,
                "ref": ref,
                "title": title,
                "why": why,
                "do": "Answer on the ticket.",
                "since": None,
                "link": f"#/t/{repo}/{number}",
                "url": _item_url(urls, repo, number),
                "options": options if source == "options" else [],
                "options_problems": [str(problem) for problem in problems],
                "labels": labels,
            }
        )
    return items


def _agent_items(agents, claims, repo_maps=None, urls=None):
    """The agent-lost and agent-failed items from the agent rows. Pure."""
    items = []
    if not isinstance(agents, (list, tuple)):
        return items
    if not isinstance(claims, (set, frozenset)):
        try:
            claims = set(claims or ())
        except TypeError:
            claims = set()
    for row in agents:
        if not isinstance(row, dict):
            continue
        repo = row.get("repo")
        number = row.get("number")
        if not _ticket_key(repo, number):
            continue
        state = row.get("state")
        derived = row.get("derived")
        role = row.get("role")
        role = role if isinstance(role, str) and role else "agent"
        title = row.get("title") or row.get("doing") or "unknown"
        title = title if isinstance(title, str) and title else "unknown"
        project = row.get("project")
        project = project if isinstance(project, str) else None
        ref = f"{repo}#{number}"
        last_seen = row.get("last_seen")
        since = last_seen if _is_number(last_seen) else None
        link = f"#/a/{row.get('id')}" if isinstance(row.get("id"), str) else "#/"
        url = _item_url(urls, repo, number)
        if state == "stale":
            why = "The process is gone and no exit was recorded."
            from korapy import repomaps

            if repomaps.project_tracker_key(project, (repo, number), repo_maps) in claims:
                why += " The ticket is still claimed, so nothing else will pick it up."
            items.append(
                {
                    "kind": "agent-lost",
                    "project": project,
                    "ref": ref,
                    "title": title,
                    "why": why,
                    "do": "Resume it, or release the claim.",
                    "since": since,
                    "link": link,
                    "url": url,
                }
            )
        elif state == "finished" and derived == "timed-out":
            items.append(
                {
                    "kind": "agent-failed",
                    "project": project,
                    "ref": ref,
                    "title": title,
                    "why": f"The {role} ran past its timeout.",
                    "do": "Fix the cause and resume, or release the claim.",
                    "since": since,
                    "link": link,
                    "url": url,
                }
            )
        elif state == "finished" and derived == "failed":
            items.append(
                {
                    "kind": "agent-failed",
                    "project": project,
                    "ref": ref,
                    "title": title,
                    "why": f"The {role} exited with an error.",
                    "do": "Fix the cause and resume, or release the claim.",
                    "since": since,
                    "link": link,
                    "url": url,
                }
            )
    return items


def _stuck_items(ticket_rows, now, urls=None):
    """The stuck items: stage age over the per-stage constant. Pure.

    Thresholds read through `tickets.STUCK_AFTER_S`, the one owner of
    the stuck constants. A row with no `since`, a `since` in the
    future, or a merged row never sticks.
    """
    items = []
    if not isinstance(ticket_rows, (list, tuple)):
        return items
    for row in ticket_rows:
        if not isinstance(row, dict):
            continue
        stage = row.get("stage")
        limit = STUCK_AFTER_S.get(stage)
        if limit is None:
            continue
        since = row.get("since")
        if not _is_number(since):
            continue
        age = now - since
        if not _is_number(age) or age <= limit:
            continue
        repo = row.get("repo")
        number = row.get("number")
        if not _ticket_key(repo, number):
            continue
        title = row.get("title")
        title = title if isinstance(title, str) and title else "unknown"
        project = row.get("project")
        project = project if isinstance(project, str) else None
        items.append(
            {
                "kind": "stuck",
                "project": project,
                "ref": f"{repo}#{number}",
                "title": title,
                "why": (
                    f"In '{stage}' for {format_span(age)};"
                    f" tickets usually leave '{stage}' in under {format_span(limit)}."
                ),
                "do": "Open the ticket's timeline for the cause.",
                "since": since,
                "link": f"#/t/{repo}/{number}",
                "url": _item_url(urls, repo, number),
            }
        )
    return items


def _ci_failed_items(ticket_rows, failed_checks, live_tickets, repo_maps=None, urls=None):
    """The ci-failed items: shipping, failed checks, no agent. Pure.

    `failed_checks` maps `(tracker repo, number)` to the check failure
    time (or None when the time was not recorded). A shipping ticket
    with a live agent on it is the loop's to watch, never the maintainer's.
    Ticket and agent spellings join through `repomaps.project_tracker_key`,
    so a short registry repo matches its tracker-spelled store row.
    """
    items = []
    if not isinstance(ticket_rows, (list, tuple)):
        return items
    if not isinstance(failed_checks, dict):
        return items
    if not isinstance(live_tickets, (set, frozenset)):
        live_tickets = set()
    for row in ticket_rows:
        if not isinstance(row, dict):
            continue
        if row.get("stage") != "shipping":
            continue
        repo = row.get("repo")
        number = row.get("number")
        if not _ticket_key(repo, number):
            continue
        title = row.get("title")
        title = title if isinstance(title, str) and title else "unknown"
        project = row.get("project")
        project = project if isinstance(project, str) else None
        from korapy import repomaps

        key = repomaps.project_tracker_key(project, (repo, number), repo_maps)
        if key not in failed_checks:
            continue
        if key in live_tickets:
            continue
        since = row.get("since")
        since = since if _is_number(since) else None
        items.append(
            {
                "kind": "ci-failed",
                "project": project,
                "ref": f"{repo}#{number}",
                "title": title,
                "why": "Its checks failed and no agent is on the ticket.",
                "do": "Fix the failing checks, then merge the pull request.",
                "since": since,
                "link": f"#/t/{repo}/{number}",
                "url": _item_url(urls, repo, number),
            }
        )
    return items


def _limit_blocked_items(ticket_rows, drive_view, urls=None):
    """The limit-blocked items from the drive's named waits. Pure.

    Only waits whose skip code names a limit (`LIMIT_CODES`) list: a
    row, hold, block or area skip waits on something else. The project
    and title join through the tickets rows, the one owner of that
    attribution; a wait for a ticket with no row is stale evidence and
    stays unlisted. A missing or broken drive section lists nothing.
    """
    items = []
    if not isinstance(ticket_rows, (list, tuple)):
        return items
    if not isinstance(drive_view, dict) or "error" in drive_view:
        return items
    waits = drive_view.get("waits")
    if not isinstance(waits, (list, tuple)):
        return items
    by_ticket = {}
    for row in ticket_rows:
        if not isinstance(row, dict):
            continue
        repo = row.get("repo")
        number = row.get("number")
        if _ticket_key(repo, number):
            by_ticket.setdefault((repo, number), row)
    for entry in waits:
        if not isinstance(entry, dict):
            continue
        if entry.get("code") not in LIMIT_CODES:
            continue
        ticket = entry.get("ticket")
        if not isinstance(ticket, str):
            continue
        name, sep, digits = ticket.rpartition("#")
        if not sep or not name or not digits.isdigit():
            continue
        key = (name, int(digits))
        row = by_ticket.get(key)
        if row is None:
            continue
        words = LIMIT_WORDS.get(entry.get("code"), "a limit")
        stripped = wait_words(ticket, entry.get("reason"))
        title = row.get("title")
        title = title if isinstance(title, str) and title else "unknown"
        project = row.get("project")
        project = project if isinstance(project, str) else None
        items.append(
            {
                "kind": "limit-blocked",
                "project": project,
                "ref": f"{row.get('repo')}#{row.get('number')}",
                "title": title,
                "why": f"A limit said no: {stripped} ({words}).",
                "do": "Free the limit or wait for the reset.",
                "since": None,
                "link": "#/limits",
                "url": _item_url(urls, row.get("repo"), row.get("number")),
            }
        )
    return items


def _doctor_items(failing):
    """The doctor items, one per failing check row. Pure."""
    items = []
    if not isinstance(failing, (list, tuple)):
        return items
    for row in failing:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not name:
            continue
        detail = row.get("detail")
        detail = detail if isinstance(detail, str) and detail else "unknown"
        fix = row.get("fix")
        fix = fix if isinstance(fix, str) and fix else "unknown"
        items.append(
            {
                "kind": "doctor",
                "project": None,
                "ref": name,
                "title": name,
                "why": detail,
                "do": fix,
                "since": None,
                "link": "#/limits",
                # A doctor item names a check, never a ticket: the
                # address stays empty, like every item with no ticket.
                "url": "",
            }
        )
    return items


def _held_count(holds):
    """Tickets held plus a paused or frozen loop, from the holds section."""
    if not isinstance(holds, dict):
        return 0
    count = 0
    loop = holds.get("loop")
    if isinstance(loop, dict) and (loop.get("paused") is True or loop.get("frozen") is True):
        count += 1
    tickets = holds.get("tickets")
    if isinstance(tickets, (list, tuple)):
        count += sum(1 for ticket in tickets if isinstance(ticket, dict))
    return count


def _verdict(items, running, waiting, held):
    """The verdict: counts and one plain sentence. Pure."""
    count = len(items)
    if count == 0:
        sentence = f"Nothing needs you ({running} running, {waiting} waiting, {held} held)."
    elif count == 1:
        sentence = f"1 thing needs you ({running} running, {waiting} waiting, {held} held)."
    else:
        sentence = f"{count} things need you ({running} running, {waiting} waiting, {held} held)."
    return {
        "needs_you": count,
        "running": running,
        "waiting": waiting,
        "held": held,
        "sentence": sentence,
    }


def build_section(
    *, now, agents, tickets, drive_view, doctor_view, holds, collected, repo_maps=None
):
    """The `needs_you` section from the snapshot's own rows. Pure.

    `agents` and `tickets` are the built snapshot rows (or their
    `{"error"}` bodies); `drive_view` the drive section (or its error
    body); `doctor_view` the recorded doctor checks (or None, or the
    exception reading them raised); `holds` the built holds section;
    `collected` the `gather` result (None reads no decisions; the
    exception collecting it raised errors the section, like the
    tickets section when the same store is unreadable). `repo_maps` is
    the per-project short-to-tracker maps: agent and ticket spellings
    join through `repomaps.project_tracker_key`, so a short registry
    repo matches its tracker-spelled store row; None joins on the
    ticket spelling as-is. A broken section input skips its kinds,
    never the section: only a wrong-typed input reads the `{"error"}`
    body. Items sort by kind order, then project and ref, so the list
    is stable across passes.
    """
    if not isinstance(now, (int, float)) or isinstance(now, bool):
        return {"error": f"now is {type(now).__name__}, want epoch seconds"}
    for name, value in (
        ("agents", agents),
        ("tickets", tickets),
        ("drive_view", drive_view),
        ("holds", holds),
    ):
        if not isinstance(value, (list, tuple, dict)) and not isinstance(value, Exception):
            if value is None and name in ("agents", "tickets"):
                return {"error": f"{name} section was not collected"}
            if not isinstance(value, (list, tuple, dict)):
                return {"error": f"{name} is {type(value).__name__}, want the built section"}
    if collected is None:
        collected = {}
    if isinstance(collected, Exception):
        text = str(collected) or repr(collected)
        return {"error": f"needs-you inputs unreadable: {text}"}
    if not isinstance(collected, dict):
        return {"error": f"collected is {type(collected).__name__}, want the gather result"}
    decisions = collected.get("decisions", [])
    claims = collected.get("claims", set())
    failed_checks = collected.get("failed_checks", {})
    urls = collected.get("urls", {})
    if not isinstance(claims, (set, frozenset, list, tuple)):
        claims = set()
    if not isinstance(urls, dict):
        urls = {}
    items = []
    items.extend(_decision_items(decisions, urls))
    if not (isinstance(agents, dict) and set(agents) == {"error"}):
        items.extend(_agent_items(agents, claims, repo_maps, urls))
    live_tickets = set()
    if not (isinstance(agents, dict) and set(agents) == {"error"}):
        from korapy import repomaps as _repomaps

        for row in agents if isinstance(agents, (list, tuple)) else ():
            if not isinstance(row, dict) or row.get("state") != "live":
                continue
            if _ticket_key(row.get("repo"), row.get("number")):
                project = row.get("project")
                project = project if isinstance(project, str) else None
                live_tickets.add(
                    _repomaps.project_tracker_key(
                        project, (row.get("repo"), row.get("number")), repo_maps
                    )
                )
    if not (isinstance(tickets, dict) and set(tickets) == {"error"}):
        items.extend(_stuck_items(tickets, now, urls))
        items.extend(_ci_failed_items(tickets, failed_checks, live_tickets, repo_maps, urls))
        items.extend(_limit_blocked_items(tickets, drive_view, urls))
    items.extend(_doctor_items(doctor_failing(doctor_view)))
    rank = {kind: order for order, kind in enumerate(KINDS)}
    items.sort(
        key=lambda item: (rank.get(item["kind"], len(rank)), item.get("project") or "", item["ref"])
    )
    if isinstance(agents, (list, tuple)):
        running = sum(1 for row in agents if isinstance(row, dict) and row.get("state") == "live")
    else:
        running = 0
    waiting = sum(1 for item in items if item["kind"] == "limit-blocked")
    return {"items": items, "verdict": _verdict(items, running, waiting, _held_count(holds))}


def gather(
    *, store=None, project_by_repo=None, comments_for=None, now=None, answered_max_age_s=None
):
    """The decision inputs from the host's board store.

    `store` is a board store (None opens the host's and closes it
    before returning); a missing store file reads as no decisions,
    never an error, since decisions only exist after a sync writes
    them. `project_by_repo` maps tracker
    repos to project names (None resolves it from the registered
    projects through `repomaps.production_repo_maps`, so the section
    and the dispatch pass never disagree on who drives what).
    `comments_for(repo, number)` reads one ticket's comment bodies
    oldest first (None reads no comments: the snapshot stays offline
    and a block a maintainer posted as a comment waits for a caller
    that can read it). A `comments_for` throw propagates, and a
    wrong-typed return raises, so a future wiring breaks closed as a
    section error instead of silently reading the body only. The
    Options block scans the body, then the comments, and the first
    block yielding an option wins; a started block with no option
    under it never wins, so a stale body header cannot shadow a
    valid comment block. Only open
    tickets list: a closed ticket with the label is decided already. A
    tracker repo two projects drive reads as the first project by
    name, so no decision double-counts. `urls` maps every ticket row
    `(repo, number)` to the ticket's address on the forge, cleaned
    through `clean_text`: the tracker adapter is the only code that
    knows the forge's URL shapes, and `build_section` reads the map
    for every item kind naming a ticket (empty when the item names
    no ticket, or no address is on file). `options_problems` ride
    only emitted items: a malformed-only block with no label emits
    no item, so its problems list nowhere. `failed_checks` reads
    empty: no host writer records check state yet, so the kind stays
    wired but quiet until one lands. `now` and `answered_max_age_s`
    gate answered tickets once `comments_for` is wired: an open ticket
    whose maintainer answer is on file and whose `needs-decision`
    label is gone never lists while claimed (a resumed worker is on
    it, so it is acted on and never a decision), and otherwise lists
    only once it aged past the window (a refused close or resume needs
    attention again); a fresh answered ticket the drive still owes a
    close or resume to never lists, so once `comments_for` is wired
    the answered no-code ticket stops reading as a decision the
    moment it is answered. A stale label-only free-text answer with
    no Options block anywhere revives as a label decision once it
    ages past the window, so it lists for attention again instead
    of nowhere. The revived row keeps `source` as `label` for shape
    compatibility but records `revived` as true, so the item reason
    names the stale answer instead of the gone label. With
    `comments_for` None no answer is ever
    on file: every decision lists as before, and no answered ticket
    ages into attention on that path (the snapshot stays offline and
    never reads comments). With neither setting every decision lists
    as before.
    Raises the store, settings or record error for the caller to file
    as the section error.
    """
    from korapy import answer as answer_mod
    from korapy import board, projects, repomaps

    if store is None:
        import os

        if not os.path.exists(board.db_path()):
            return {"decisions": [], "claims": set(), "failed_checks": {}, "urls": {}}
        with board.open_store() as owned:
            return gather(
                store=owned,
                project_by_repo=project_by_repo,
                comments_for=comments_for,
                now=now,
                answered_max_age_s=answered_max_age_s,
            )
    if project_by_repo is None:
        registered = projects.load_all()
        project_by_repo = {}
        maps = repomaps.production_repo_maps(registered)
        for project in registered:
            for tracker in maps.get(project.name, {}).values():
                project_by_repo.setdefault(tracker, project.name)
    issues = [item for item in store.items() if board.is_ticket(item)]
    decisions = []
    claims = set()
    urls = {}
    # One claim read for the whole board (like `tickets.gather`): the
    # store is the same fact, so the two never disagree, and neither
    # ever pays one query per ticket.
    held_all = store.claims_all()
    for issue in issues:
        urls[(issue.repo, issue.number)] = clean_text(issue.url)
        if issue.state != "open":
            continue
        if (issue.repo, issue.number) in held_all:
            claims.add((issue.repo, issue.number))
        labels = issue.labels if isinstance(issue.labels, list) else []
        bodies = [issue.body]
        if comments_for is not None:
            comments = comments_for(issue.repo, issue.number)
            if not isinstance(comments, (list, tuple)):
                raise TypeError(
                    "comments_for must return a list or tuple of comment bodies, "
                    f"got {type(comments).__name__} for {issue.repo}#{issue.number}"
                )
            bodies.extend(comments)
        options, problems = parse_options(*bodies)
        source = None
        if options:
            source = "options"
        elif _NEEDS_DECISION in labels:
            source = "label"
        revived = False
        if source is None:
            # A stale label-only free-text answer carries no Options
            # block and no label, so it has no source yet: revive it
            # as a label decision once it ages past the window, so it
            # lists for attention again instead of nowhere.
            if now is not None and answered_max_age_s is not None and _NEEDS_DECISION not in labels:
                marker = answer_mod.marker_line(issue.repo, issue.number)
                if answer_mod.find_answer(bodies[1:], marker) is not None:
                    if (issue.repo, issue.number) not in claims:
                        stale = answer_mod.stale_answered(
                            [issue],
                            {(issue.repo, issue.number): bodies[1:]},
                            now=now,
                            max_age_s=answered_max_age_s,
                        )
                        if stale:
                            source = "label"
                            revived = True
            if source is None:
                continue
        if now is not None and answered_max_age_s is not None and _NEEDS_DECISION not in labels:
            marker = answer_mod.marker_line(issue.repo, issue.number)
            if answer_mod.find_answer(bodies[1:], marker) is not None:
                if (issue.repo, issue.number) in claims:
                    continue
                stale = answer_mod.stale_answered(
                    [issue],
                    {(issue.repo, issue.number): bodies[1:]},
                    now=now,
                    max_age_s=answered_max_age_s,
                )
                if not stale:
                    continue
        decisions.append(
            {
                "repo": issue.repo,
                "number": issue.number,
                "ref": f"{issue.repo}#{issue.number}",
                "title": issue.title if isinstance(issue.title, str) else "",
                "project": project_by_repo.get(issue.repo),
                "source": source,
                "options": options,
                "options_problems": problems,
                "labels": [label for label in labels if isinstance(label, str)],
                "revived": revived,
            }
        )
    decisions.sort(key=lambda entry: (entry["project"] or "", entry["repo"], entry["number"]))
    return {"decisions": decisions, "claims": claims, "failed_checks": {}, "urls": urls}
