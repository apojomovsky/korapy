"""Board drift: the cards out of step with their issues, found in one place.

The board step (``sync.sync_board_repo``) records drift verdicts every
poll through ``reconcile``; ``korapy board sweep`` lists and fixes them
on demand; the doctor and the dashboard read the recorded flags. This
module holds the pure core every writer shares: normalizing poll and
store cards, deciding which ones drifted, and rendering the moves.
Store flag reads and writes ride on the passed store; every tracker
call stays with the caller, so tests inject fakes at the reader seam.
"""

import math
from typing import NamedTuple

from korapy import board, boardstatus, hold, quotacli, settings

settings.register(
    "board.claimed_max_age_s",
    int,
    86400,
    "seconds a claimed card may sit with no live agent and no open pull request before it counts as stale",
)

#: Seconds a claimed card may sit with no live agent and no open pull
#: request before the stale check names it. The one default behind
#: the ``board.claimed_max_age_s`` setting above.
DEFAULT_CLAIMED_MAX_AGE_S = 86400


class Card(NamedTuple):
    """One card's drift inputs: where it is, what it shows, when it changed."""

    repo: str
    number: int
    state: str  # "open" | "closed"
    status: str  # the live Status display name, "" when unset
    updated_at: float  # the card's last change, the drift's earliest start


class Move(NamedTuple):
    """One card out of step: the issue state and the move that fixes it."""

    repo: str
    number: int
    state: str
    current: str  # the live Status display name, "" when unset or missing
    derived: str  # the derived key for a set-move, "" for an add-move
    kind: str  # "add" (onto the board) | "set" (Status to ``want``)
    want: str  # the Status display name to set, "" for an add-move
    age_s: float  # seconds out of step, from the card's last change


def open_issues(cards) -> tuple:
    """The open issues among ``cards``, in order. Pure.

    The one reading set every Status path resolves claims and pulls
    for: a closed card derives Done whatever its claim or pulls say,
    and a pull-request card carries no Status, so a claim row behind
    either is never read. ``board.is_ticket`` decides the kind, so the
    sweep's normalized cards (issues only, no kind) read as issues;
    None reads as empty.
    """
    return tuple(card for card in cards or () if board.is_ticket(card) and card.state != "closed")


def poll_cards(found) -> list:
    """Poll readings as cards: issues only, oldest first.

    Pull-request rows are never tickets, like everywhere else. A
    missing or foreign board status reads as unset, never as a guess.
    """
    cards = []
    for item in found:
        if getattr(item, "kind", "issue") != "issue":
            continue
        extra = getattr(item, "extra", None)
        status = extra.get("board_status") if isinstance(extra, dict) else ""
        cards.append(
            Card(
                item.repo,
                item.number,
                item.state,
                status if isinstance(status, str) else "",
                item.updated_at,
            )
        )
    return sorted(cards, key=lambda card: (card.repo, card.number))


def store_cards(rows) -> list:
    """Stored open rows as cards, for the missing-from-board check."""
    cards = []
    for row in rows:
        extra = row.extra if isinstance(row.extra, dict) else {}
        status = extra.get("board_status", "")
        cards.append(
            Card(
                row.repo,
                row.number,
                row.state,
                status if isinstance(status, str) else "",
                row.tracker_updated_at,
            )
        )
    return sorted(cards, key=lambda card: (card.repo, card.number))


def _want_name(names, option_id, derived):
    """The display name behind one written option id, deterministically.

    Two names behind one id resolve to the sorted first; an id the
    live board no longer offers falls back to the derived key, so the
    plan still names the move when the mapping itself is broken.
    """
    reverse: dict = {}
    for name in sorted(names):
        reverse.setdefault(names[name], name)
    return reverse.get(option_id, derived)


def status_moves(
    cards, *, names, ids, claims, records, pulls, pulls_error="", now, held=None, merged=None
) -> tuple:
    """``(moves, notes)`` for the cards on the board. Pure.

    A card whose ``decide`` says write is drifted; a card a person
    moved (live differs from the record with the derived state
    unchanged) rests, as does a card already at its derived value.
    Open cards rest with one note each when the pulls listing is
    unknown, the way the pass rests them; closed cards derive Done
    with no pulls. An in-scope merged linked pull derives Done while
    the issue stays open, scoped the way the dispatch gate scopes it
    by the caller. ``names`` maps live display names to option ids,
    ``ids`` derived keys to option ids, ``claims`` holds live-claimed
    ``(repo, number)`` keys (dead claims read as unclaimed, so the
    caller filters them out), ``records`` the last-set records,
    ``merged`` the issue numbers holding an in-scope merged linked
    pull (None reads as unknown, like ``pulls``). ``held`` holds the
    keys the maintainer holds: a held card is never Claimed, so it
    derives Done (merged pull), In review (open pull) or Available.
    """
    held_keys = set(held) if held is not None else set()
    moves: list = []
    notes: list = []
    for card in sorted(cards, key=lambda item: (item.repo, item.number)):
        key = (card.repo, card.number)
        if card.state == "closed":
            has_open_pull = False
            has_merged_pull = False
        elif pulls is None or merged is None:
            notes.append(f"{card.repo}#{card.number}: {pulls_error}")
            continue
        else:
            has_open_pull = card.number in pulls
            has_merged_pull = card.number in merged
        claimed = key in claims
        derived = boardstatus.derive(
            card.state,
            has_open_pull,
            claimed,
            held=key in held_keys,
            has_merged_pull=has_merged_pull,
        )
        current = names.get(card.status) if card.status else ""
        action, payload = boardstatus.decide(current, records.get(key), derived, ids)
        if action != "write":
            continue
        moves.append(
            Move(
                card.repo,
                card.number,
                card.state,
                card.status,
                derived,
                "set",
                _want_name(names, payload, derived),
                max(0.0, now - card.updated_at),
            )
        )
    return tuple(moves), tuple(notes)


def missing_moves(cards, *, present, now) -> tuple:
    """The open stored cards missing from the board. Pure.

    ``cards`` are normalized open store rows; ``present`` holds the
    ``(repo, number)`` pairs the poll saw. A missing card's Status is
    unknown until it is adopted, so the move names no derived state.
    """
    moves = []
    for card in sorted(cards, key=lambda item: (item.repo, item.number)):
        if (card.repo, card.number) in present:
            continue
        moves.append(
            Move(
                card.repo,
                card.number,
                card.state,
                card.status,
                "",
                "add",
                "",
                max(0.0, now - card.updated_at),
            )
        )
    return tuple(moves)


def claimed_max_age_limit(root=None) -> int:
    """One pass's stale-claim window: the ``board.claimed_max_age_s`` setting.

    ``root`` adds the ops root's project file to the host setting;
    without one only the host setting resolves. An unreadable value
    reads as the default window through ``claimed_window_or_default``,
    so a misconfigured window names long-stale cards past the default
    instead of stalling the sweep. The one resolver every stale-claim
    reader shares, now including the doctor: the window stays
    host-wide on purpose, one age for every project, while hold labels
    still resolve per project.
    """
    return claimed_window_or_default(settings.load(root=root)["board.claimed_max_age_s"])


def claimed_window_or_default(max_age_s):
    """The stale-claim window in seconds, or the default when unreadable. Pure.

    The one normalization every stale-claim reader shares, so a
    misconfigured window names stale cards past the default instead
    of reading quiet in one layer and unknown in another.
    """
    if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)):
        return DEFAULT_CLAIMED_MAX_AGE_S
    if not math.isfinite(max_age_s) or max_age_s <= 0:
        return DEFAULT_CLAIMED_MAX_AGE_S
    return max_age_s


class StaleClaim(NamedTuple):
    """One claimed card with no live agent and no open pull request."""

    repo: str
    number: int
    age_s: float  # seconds since the claim was last touched
    last_event: str  # the last agent event, or "no registry entry"


def stale_claimed(
    rows,
    *,
    live,
    pulls=None,
    hold_label=hold.HOLD_LABEL,
    managed_prefix=None,
    now,
    max_age_s=DEFAULT_CLAIMED_MAX_AGE_S,
) -> tuple:
    """The stale claimed rows among ``rows``. Pure.

    ``rows`` are plain mappings with ``repo``, ``number`` and
    ``claimed_at``, plus the optional ``agent`` (the claim holder, or
    ``holder``), ``labels``, ``last_event`` and ``review_round`` (a
    review round never lands here). A row is stale when it names a
    holder, is not held (through ``hold.labels_held`` with
    ``hold_label``; None disables the hold read), is older than the
    window (``claimed_window_or_default``), has no live agent and no
    open pull request. ``live`` holds the ``(repo, number)`` keys with
    a live agent, or None when liveness is unknown: unknown reads
    every claim as live, so a caller without live state keeps
    today's behavior instead of flagging claims it cannot prove
    dead. ``pulls`` holds the keys with an open pull request, or
    None when the listing is unknown: unknown lists the card anyway,
    the way callers without a pulls listing read today.
    ``managed_prefix`` skips holders outside one agent namespace
    (None lists every holder). Malformed rows are skipped. Sorted by
    repo and number.
    """
    window = claimed_window_or_default(max_age_s)
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        return ()
    if live is None:
        return ()
    live_keys = set(live)
    pull_keys = set(pulls) if pulls is not None else set()
    found = []
    for item in rows or ():
        if not isinstance(item, dict):
            continue
        repo = item.get("repo")
        number = item.get("number")
        claimed_at = item.get("claimed_at")
        if (
            not isinstance(repo, str)
            or not repo
            or isinstance(number, bool)
            or not isinstance(number, int)
            or isinstance(claimed_at, bool)
            or not isinstance(claimed_at, (int, float))
        ):
            continue
        holder = item.get("agent", item.get("holder", ""))
        if not isinstance(holder, str) or not holder:
            continue
        if managed_prefix is not None and not holder.startswith(managed_prefix):
            continue
        if item.get("review_round") is True:
            continue
        if hold_label is not None and hold.labels_held(item.get("labels"), hold_label):
            continue
        key = (repo, number)
        if key in live_keys or key in pull_keys:
            continue
        age = now - claimed_at
        if age <= window:
            continue
        last_event = item.get("last_event")
        if not isinstance(last_event, str) or not last_event:
            last_event = "no registry entry"
        found.append(StaleClaim(repo, number, age, last_event))
    found.sort()
    return tuple(found)


def live_claims(claims, live) -> set:
    """The live claims among ``claims``. Pure.

    ``live`` holds the ``(repo, number)`` keys with a live agent, or
    None when liveness is unknown: unknown reads every claim as live,
    so a caller without live state keeps today's behavior instead of
    demoting claims it cannot prove dead.
    """
    if live is None:
        return set(claims)
    live_keys = set(live)
    return {key for key in claims if key in live_keys}


def reconcile(
    store,
    repo,
    *,
    cards,
    open_cards,
    present,
    names,
    ids,
    pulls,
    pulls_error="",
    merged=None,
    now,
    complete,
    status_active,
    adopt_active,
    live=None,
    held=None,
):
    """Record this poll's drift verdicts, returning ``(moves, notes)``.

    The same function the pass and the sweep share: status drift over
    the polled cards (flagged while still out of step, cleared once a
    card rests at its derived value), plus missing open rows on a
    complete poll only, when a partial view proves nothing missing. A
    complete poll also clears verdicts for rows that are neither on
    the board nor open in the store (history or gone), and for present
    cards when the status step is inactive (an unmapped project cannot
    drift). Claims are read for open cards only: a closed card derives
    Done whatever its claim says. Only live claims derive Claimed:
    ``live`` holds the ``(repo, number)`` keys with a live agent (None
    reads every claim as live), so a stale Claimed card drifts back to
    Done (merged pull), Available or In review. ``held`` holds the keys the
    maintainer holds: a held card is never Claimed. A failed poll never
    reaches here, so nothing is recorded on partial knowledge. The
    first sighting wins: a card that stays drifted keeps its original
    ``since``, seeded from the card's last change, so the recorded age
    agrees with the plan's drift age.
    """
    claims = live_claims(
        {
            (card.repo, card.number)
            for card in open_issues(cards)
            if store.claim_of(card.repo, card.number) is not None
        },
        live,
    )
    records = {
        (card.repo, card.number): store.status_set_of(card.repo, card.number) for card in cards
    }
    moves: list = []
    notes: list = []
    if status_active:
        found, notes = status_moves(
            cards,
            names=names,
            ids=ids,
            claims=claims,
            records=records,
            pulls=pulls,
            pulls_error=pulls_error,
            merged=merged,
            now=now,
            held=held,
        )
        moves.extend(found)
        flagged = {(move.repo, move.number) for move in found}
        for card in cards:
            if (card.repo, card.number) in flagged:
                store.note_drift(card.repo, card.number, now=min(now, card.updated_at))
            else:
                store.clear_drift(card.repo, card.number)
    elif complete:
        for card in cards:
            store.clear_drift(card.repo, card.number)
    if adopt_active and complete:
        for move in missing_moves(open_cards, present=present, now=now):
            moves.append(move)
            store.note_drift(move.repo, move.number, now=now - move.age_s)
    if complete:
        seen = {(card.repo, card.number) for card in cards}
        still_open = {(card.repo, card.number) for card in open_cards}
        for flagged_repo, flagged_number, _since in store.drift_flags():
            if flagged_repo != repo:
                continue
            key = (flagged_repo, flagged_number)
            if key in seen or key in still_open:
                continue
            store.clear_drift(flagged_repo, flagged_number)
    moves.sort(key=lambda move: (move.repo, move.number))
    return tuple(moves), tuple(notes)


def format_move(move) -> str:
    """One plan line: the card, the issue state and the move. Pure."""
    age = quotacli.format_age(move.age_s)
    if move.kind == "add":
        return f"{move.repo}#{move.number}: state {move.state}, add to board (drift {age})"
    return (
        f"{move.repo}#{move.number}: state {move.state}, set Status to {move.want!r} (drift {age})"
    )


def board_line(added: int, written: int, remaining: int, *, oldest=None) -> str | None:
    """One pass line when the board step changed, found drift, or still has
    issues off the board, else None.

    The dispatch pass prints the line, so the journal shows the board
    being kept; a quiet pass prints nothing. ``oldest`` names the
    oldest issue number still off the board (``repo#N``), so a stall
    is visible in the pass summary. Pure.
    """
    parts = []
    if added:
        parts.append(f"{added} added")
    if written:
        parts.append(f"{written} status set")
    if remaining:
        parts.append(f"drift remaining: {remaining}")
    if oldest is not None:
        parts.append(f"oldest off-board: {oldest}")
    if not parts:
        return None
    return "board kept: " + ", ".join(parts)
