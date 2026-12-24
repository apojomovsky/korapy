"""Candidate ordering for the dispatch pass: the section 3 order over plain data.

Required kinds first, then board priority higher first, then longest
wait oldest first, then the project, repo and number for
determinism. A project opting into ``milestone_first`` instead orders
by milestone first, but only among its own candidates. Every helper
here is pure: it reads only the candidate it is given. ``drive`` owns
the gate that consumes this order; it re-exports ``GateInput``,
``milestone_suffix`` and ``order`` so existing readers keep working.
"""

import datetime
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from korapy import admission, tracker

if TYPE_CHECKING:
    from korapy.eligibility import StartRequest, TicketRow

#: Required kinds first: resume, fix and review rounds for
#: already-claimed tickets before new starts, so in-flight work is not
#: starved by new tickets. Research waits its turn with the starts: it
#: claims and launches exactly like one.
KIND_GROUP = {
    **dict.fromkeys(admission.WAITING_KINDS, 0),
    **dict.fromkeys(admission.FRESH_KINDS, 1),
}


@dataclass(frozen=True)
class GateInput:
    """One candidate entering the gate order: who wants it, and the row.

    `request` is None for an open claimed row no project requested this
    pass: withdrawn by this pass's eligibility, which the first gate
    skips. `row` is None when the request names a ticket with no store
    row, which the first gate also skips. `wait` is the board row's
    `tracker_updated_at`, annotating the candidate with how long the
    ticket has waited.
    """

    project: str
    request: "StartRequest | None"
    row: "TicketRow | None"
    wait: float = 0.0


#: The milestone sort component for a row without an open milestone:
#: closed or missing milestones sort last, where priority decides.
_MILESTONE_LAST: tuple = (2, "", ())

#: A stored milestone due date counts as dated only in this shape: the
#: full UTC timestamp the tracker sync writes. Anything else fails
#: closed to dateless, so string compare always orders chronologically.
_DUE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z")


def _due_is_iso(due) -> bool:
    """Whether a stored milestone due date is a real UTC timestamp. Pure.

    The one check for the shape `row_milestone` normalizes on, shared
    with the plan reasons that name a stored value failing it.
    """
    if not isinstance(due, str):
        return False
    match = _DUE_RE.fullmatch(due)
    if match is None:
        return False
    year, month, day, hour, minute, second = map(int, match.groups())
    try:
        datetime.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return False
    return True


def milestone_title(extra) -> str | None:
    """The milestone title that counts, or None when unmilestoned. Pure.

    The one reader for the milestone title the tracker carried on a
    row's extra, shared by `row_milestone` and the ticket-lint R5 call
    sites: only a non-blank title counts, so a blank or missing title
    reads as no milestone and the ordering and the lint agree.
    """
    if not isinstance(extra, dict):
        return None
    title = extra.get("milestone")
    if not isinstance(title, str) or not title.strip():
        return None
    return title


def row_milestone(row) -> tuple[str | None, str | None, bool]:
    """``(title, due_on, closed)`` for a policy row. Pure.

    The one reader for the milestone the tracker carried on the row's
    extra, shared by the milestone sort and the plan reasons. Only a
    non-blank title counts, and only a full ISO UTC timestamp counts
    as dated; a missing concept, odd data, an empty title, or a due
    date outside that shape reads as no milestone (or no due date),
    so ordering never raises.
    """
    extra = getattr(row, "extra", None)
    if not isinstance(extra, dict):
        return None, None, False
    title = milestone_title(extra)
    if title is None:
        return None, None, False
    due = extra.get("milestone_due")
    if not _due_is_iso(due):
        due = None
    return title, due, bool(extra.get("milestone_closed"))


def _stored_due(row):
    """The raw stored milestone due value, even when outside ISO shape. Pure.

    A diagnostic for the plan reasons: `row_milestone` normalizes a
    bad value to no due date for the sort, and the reason names the
    stored value through here. Missing stays missing (``None``).
    """
    extra = getattr(row, "extra", None)
    if not isinstance(extra, dict):
        return None
    return extra.get("milestone_due")


def _natural_key(title: str) -> tuple:
    """A version-aware sort key for a milestone title. Pure.

    Digit runs compare numerically (``v2`` before ``v10``), the rest
    case-insensitively, so version titles order lowest first and every
    title still orders deterministically.
    """
    key = []
    for part in re.split(r"(\d+)", title, flags=re.ASCII):
        if part.isdigit():
            try:
                key.append((0, int(part)))
                continue
            except ValueError:
                pass
        key.append((1, part.lower()))
    return tuple(key)


def milestone_sort_key(row) -> tuple:
    """The milestone-first component for a policy row: lower orders earlier. Pure.

    Open milestones with a due date come first (earliest due date,
    ties by version title), then open milestones without one (lowest
    version title), then closed or missing milestones last (priority
    decides among them). `row_milestone` admits only full ISO UTC
    timestamps as dated, so the string compare orders chronologically;
    only a non-blank title counts, and odd data reads as no milestone,
    so ordering never raises.
    """
    title, due, closed = row_milestone(row)
    if title is None or closed:
        return _MILESTONE_LAST
    if due is None:
        return (1, "", _natural_key(title))
    return (0, due, _natural_key(title))


def _section3_key(item, before=(), after=()) -> tuple:
    """The shared section 3 key, with `before` and `after` slotted in. Pure.

    The one composition behind both orders: the required-kind group,
    then `before` (the milestone component for the milestone-first
    re-sort), then the priority rank and the wait, then `after` (the
    project for today's order), then the repo and number for
    determinism. Withdrawn rows (no request) sort after every
    requested kind; missing rows sort with unknown priority and zero
    wait.
    """
    return (
        KIND_GROUP.get(item.request.kind, 2) if item.request is not None else 2,
        *before,
        -tracker.priority_rank(item.row.priority if item.row is not None else ""),
        item.wait,
        *after,
        item.request.repo
        if item.request is not None
        else (item.row.repo if item.row is not None else ""),
        item.request.number
        if item.request is not None
        else (item.row.number if item.row is not None else 0),
    )


def _today_key(item) -> tuple:
    """Today's section 3 key for one candidate. Pure.

    The project, not the milestone, follows the wait, so other
    projects keep today's order byte-for-byte.
    """
    return _section3_key(item, after=(item.project,))


def _milestone_key(item) -> tuple:
    """The milestone-first key for one opted-in candidate. Pure.

    Required kinds still group first; then the milestone component
    (earliest due date, then version title, unmilestoned and
    closed-milestone last), then the priority rank, the wait, and the
    repo and number for determinism. The project is constant inside
    one project's re-sort, so it stays out of the key.
    """
    return _section3_key(
        item,
        before=(milestone_sort_key(item.row) if item.row is not None else _MILESTONE_LAST,),
    )


def milestone_suffix(row) -> str:
    """The plan-reason tail naming the row's milestone. Pure.

    The one computation for the milestone reason suffix, shared by
    the gated verdicts and the host-full shortcut: `; milestone none`
    for unmilestoned rows, `; milestone <title>` (with ` (closed)`
    for a closed milestone), and a bad-due note when the stored due
    date is outside ISO shape.
    """
    title, _, closed = row_milestone(row)
    if title is None:
        return "; milestone none"
    suffix = f"; milestone {title}"
    if closed:
        suffix += " (closed)"
    raw_due = _stored_due(row)
    if raw_due is not None and raw_due != "" and not _due_is_iso(raw_due):
        suffix += f" (bad due {raw_due})"
    return suffix


def order(entries: Sequence[GateInput], *, milestone_first=frozenset()) -> list[GateInput]:
    """The candidates in section 3 order. Pure.

    Required kinds first, then board priority higher first, then longest
    wait oldest first, then the project, repo and number for
    determinism. Withdrawn rows (no request) sort after every requested
    kind; missing rows sort with unknown priority and zero wait.
    `milestone_first` names the projects whose candidates instead
    order by milestone first (earliest due date, then version title,
    unmilestoned and closed-milestone last) ahead of the priority rank,
    but only among that project's own candidates: each opted-in
    project's entries re-sort by the milestone key into the slots
    today's order gives them, and every other candidate stays exactly
    where today puts it. With the setting off the order is byte-identical
    to the plain call.
    """
    opted = set(milestone_first or ())
    ranked = sorted(entries, key=_today_key)
    staged = {}
    for project in opted:
        group = [item for item in ranked if item.project == project]
        if group:
            staged[project] = iter(sorted(group, key=_milestone_key))
    if not staged:
        return ranked
    return [next(staged[item.project]) if item.project in staged else item for item in ranked]
