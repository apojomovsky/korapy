"""Ready-made eligibility policies: startable tickets from one entry line.

A project opts in from its registration file instead of writing policy
code::

    eligibility = "korapy.policies:basic"

The policy follows the eligibility contract in `docs/04-dispatch-loop.md`
section 2: it is pure, reading only the rows and `now` it is given, and
returns one `StartRequest` of kind `start` per startable ticket. Weight
carries the board priority rank so the drive loop orders heaviest first.
A claimed row the project still wants is requested too: a `start`
request on an already-claimed row is a gate no-op, so requesting
in-flight rows changes no start verdict and only keeps the restart path
open for them. A row with an open linked pull is requested like any
other: the gate refuses the fresh start, so the request never launches
one, and requesting keeps the row visible for the reviewer takeover and
the merge-ready verdicts instead of withdrawing it by omission.
"""

import re
from collections.abc import Sequence

from korapy import eligibility, tracker

#: Standalone title word that holds a ticket for the maintainer. The match is a
#: whole word and case sensitive: a title such as "cutover (HOLD for
#: approval)" is held, while "holding pattern" is not.
HOLD_TITLE_WORD = "HOLD"
"""Standalone title word that holds a ticket for the maintainer; matched whole-word."""

_HOLD_TITLE_RE = re.compile(r"\b" + re.escape(HOLD_TITLE_WORD) + r"\b")


def _selectable(
    row: eligibility.TicketRow, *, ready: str = "", hold_label: str = tracker.HOLD_LABEL
) -> bool:
    """Whether basic returns a start request for this row. Pure.

    Open, unheld, with no in-scope merged linked pull, claimed or
    not: a missing or non-string title reads as empty and a non-tuple
    labels value reads as none, so odd data selects or skips without
    raising. A non-empty `ready` requires that label on the row: an
    unlabelled ticket is never selected, claimed or not, so a project
    that opts into `board.ready` dispatches only labelled tickets; an
    empty `ready` selects as before. Unreadable pulls (None) are never
    selected: a ticket whose links the pass could not read fails
    closed here, as in the gate. An in-scope merged linked pull means
    the work landed since the current claim start (or with no claim
    behind it), so the ticket stays withdrawn; a pull merged before
    the claim start reads as landed-before-this-round and still
    selects, as does a pull closed without merging. An open linked
    pull never withdraws here: the gate already owns that decision (it
    refuses a fresh start while the pull is open, routes a finished
    worker's claim to a reviewer takeover, and grades an approving
    record as merge-ready), so a second filter here would only hide
    the row before the gate can refuse or route it, and would let the
    stuck sweep release a finished worker's claim as merely withdrawn.
    A research row skips both pulls checks, as in the gate: it
    finishes as a Findings comment and never waits on a pull request.
    A researched row is never selected: its Findings comment already
    finished it, so selecting it would research it twice. `hold_label`
    carries the resolved `board.hold_label`: a row carrying it is never
    selected, so the policy agrees with the gate, which refuses the
    same label. An empty `hold_label` reads as the default, failing
    closed: the hold never opts out through this parameter. The
    people-owned labels always hold too, whatever the configured hold
    label is: a row carrying `needs-decision`, `needs-hardware` or
    `needs-triage` is never selected. Dependency blocks do not withdraw
    here: a row carrying `blocked_by` refs is still requested, and the
    gate refuses it with the blocker named, so `--plan` shows why.
    """
    if row.state != "open":
        return False
    if row.external:
        return False
    labels = row.labels if isinstance(row.labels, tuple) else ()
    if ready and ready not in labels:
        return False
    if tracker.RESEARCHED in labels:
        return False
    if (hold_label or tracker.HOLD_LABEL) in labels:
        return False
    if any(
        label in (tracker.NEEDS_DECISION, tracker.NEEDS_HARDWARE, tracker.NEEDS_TRIAGE)
        for label in labels
    ):
        return False
    title = row.title if isinstance(row.title, str) else ""
    if _HOLD_TITLE_RE.search(title):
        return False
    if "blocked" in labels:
        return False
    if tracker.RESEARCH in labels:
        return True
    if row.pulls is None:
        return False
    if eligibility.merged_pull(row) is not None:
        return False
    return True


def _kind(row: eligibility.TicketRow) -> str:
    """The request kind for a selectable row: research for questions. Pure."""
    labels = row.labels if isinstance(row.labels, tuple) else ()
    if tracker.RESEARCH in labels:
        return "research"
    return "start"


def basic(
    rows: Sequence[eligibility.TicketRow],
    *,
    now: float,
    ready: str = "",
    hold_label: str = tracker.HOLD_LABEL,
) -> list[eligibility.StartRequest]:
    """One start request per startable ticket, in row order. Pure.

    `now` is accepted for the eligibility contract and unused: whether a
    ticket is startable depends only on the rows. `ready` carries the
    project's resolved `board.ready` label: empty (the default) selects
    as before, non-empty requires that label on every selected row, so
    only labelled tickets dispatch. `hold_label` carries the resolved
    `board.hold_label` (defaulting to the shared `tracker.HOLD_LABEL`
    fact): a row carrying it is never selected. The request weight is
    the shared `tracker.priority_rank`, the same rank the drive loop
    sorts by, so the two orders can never disagree. A research ticket
    is selected like any other, but asks for kind `research` so the
    loop starts it with the research worker prompt. Equal weights keep
    row order; the drive loop breaks those ties by (repo, number).
    """
    return [
        eligibility.StartRequest(
            repo=row.repo,
            number=row.number,
            kind=_kind(row),
            weight=tracker.priority_rank(row.priority),
        )
        for row in rows
        if _selectable(row, ready=ready, hold_label=hold_label)
    ]
