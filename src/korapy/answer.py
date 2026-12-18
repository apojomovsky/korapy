"""`korapy answer`: the maintainer's answer on a ticket awaiting decision.

A ticket carrying `needs-decision` waits on the maintainer; the loop never
starts it. The maintainer answers with the option number from the
ticket's `Options:` block, with free text, or with both (an option
plus a note). The verb posts one comment carrying the maintainer
marker (the idempotency key the retry matches on), removes
`needs-decision` so the loop picks the ticket back up, and the next
`korapy sync` (or drive pass) refreshes the ticket from the tracker
write.

Idempotent like the `github comment --expect` verb: the marker line
is the key, matched as a whole comment line, so answering twice posts
once and says so. The comment posts before the label leaves, so a
failed post keeps the label and the retry still converges; removing
an absent label succeeds. One operator at a time: the verb takes no
lock, so two concurrent answers of the same ticket can each post.
A question stays open until an answer lands after it: asking again
while one is open says so instead of posting twice, and asking anew
once the earlier question was answered posts again.

Tickets go through the tracker, the seam every ticket write uses;
only the GitHub adapter calls `gh`. The Options parse lives in
`needsyou`, the one owner of the block (the snapshot's options
field reads through it), imported here, so the verb and the
dashboard never disagree on what counts as an option. Both the
chosen option and the free text ride through the same cleaner, so
hostile text reads the same way whichever flag carried it.

A ticket carrying a risky label (`security`, `money`,
`public-interface`) needs `--confirm`: the verb prints why and stops
with a usage error until the maintainer confirms.
"""

from typing import NamedTuple

from korapy import needsyou
from korapy import tracker as iface

#: Labels that need an explicit `--confirm` before an answer lands.
RISKY_LABELS = ("security", "money", "public-interface")


class UsageError(ValueError):
    """An answer flag or ref is unusable (maps to exit 4 at the CLI)."""


class Refused(RuntimeError):
    """The ticket needs no answer (maps to exit 1: nothing to do)."""


class AnswerResult(NamedTuple):
    """One answered (or already-answered) ticket: its marker line."""

    marker: str
    already: bool


def marker_line(tracker_repo, number):
    """The idempotency key: the comment's first line for one ticket."""
    return f"Maintainer answer on {tracker_repo}#{number}"


def question_marker_line(tracker_repo, number):
    """The idempotency key for a discuss post: the comment's first line."""
    return f"Maintainer question on {tracker_repo}#{number}"


def parse_ref(text):
    """`(repo, number)` for a `REPO#N` ticket ref, else `UsageError`."""
    repo, mark, raw = str(text or "").rpartition("#")
    if not mark or not repo.strip() or not raw.strip().isdigit():
        raise UsageError(f"korapy answer needs a REPO#N ref, got {text!r}")
    number = int(raw.strip())
    if number < 1:
        raise UsageError(f"korapy answer needs a REPO#N ref, got {text!r}")
    return repo.strip(), number


def comment_body(*, marker, chosen=None, option=None, total=None, note=None):
    """The one ticket comment for an answer. Pure.

    The first line is the marker: the whole-line idempotency key the
    retry matches on. The chosen option rides verbatim on its own
    line when one was picked; the free text rides as the answer, or
    as a note beside an option.
    """
    lines = [marker, ""]
    if chosen is not None:
        lines.append(f"Chosen option ({option} of {total}): {chosen}")
    if note is not None:
        if chosen is not None:
            lines.append(f"Note: {note}")
        else:
            lines.append(f"Answer: {note}")
    return "\n".join(lines) + "\n"


def _risky(labels):
    """The risky labels on a ticket, in label order. Pure."""
    risky = {str(name).lower() for name in RISKY_LABELS}
    return [label for label in labels or () if str(label).lower() in risky]


def _already_answered(comments, marker):
    """Whether any comment already carries the marker as a whole line."""
    return any(marker == line for body in comments or () for line in str(body).splitlines())


def _last_marker_index(comments, marker):
    """The newest comment index carrying the marker as a whole line.

    Comments read oldest first, so the last index is the newest
    post. `None` when no comment carries the marker.
    """
    last = None
    for index, body in enumerate(comments or ()):
        if any(marker == line for line in str(body).splitlines()):
            last = index
    return last


def find_answer(comments, marker):
    """The newest answer comment body carrying `marker`, else None. Pure.

    Comments read oldest first; the last comment carrying the marker
    as a whole line wins, so a re-answer supersedes the first one.
    Non-string bodies are ignored, never an error.
    """
    found = None
    for body in comments or ():
        if not isinstance(body, str):
            continue
        if any(marker == line for line in body.splitlines()):
            found = body
    return found


def chosen_option(answer_body):
    """The chosen option text in one answer comment, else None. Pure.

    Reads the `Chosen option (X of N): <text>` line the answer verb
    posts beside an option pick; free-text answers carry no such line
    and read as None. The text is stripped, and an empty pick reads
    as None too, so a malformed line never ships an empty decision.
    """
    if not isinstance(answer_body, str) or not answer_body:
        return None
    for line in answer_body.splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith("chosen option"):
            continue
        _, _, text = stripped.partition(":")
        text = text.strip()
        return text or None
    return None


def wants_close(chosen):
    """Whether a chosen option asks to close the ticket. Pure.

    A close pick names closing plainly (`close`, `closes`, `closed`,
    `closing` as a whole word, case-insensitive), so a no-code answer
    that lands elsewhere still resumes the worker instead of closing
    the wrong ticket. Anything else, including an empty pick, reads
    as resume.
    """
    import re as _re

    if not isinstance(chosen, str) or not chosen.strip():
        return False
    return _re.search(r"\bclos(?:e|es|ed|ing)\b", chosen, _re.IGNORECASE) is not None


def pending_followup(*, state, labels, comments, marker):
    """The answer followup one ticket still owes, else None. Pure.

    Returns `"close"` when the newest maintainer answer picks a
    closing option, `"resume"` when it answers anything else, and
    None when there is no answer to act on: a missing answer comment,
    a closed ticket, or a ticket still carrying `needs-decision`
    (the maintainer has not answered yet). Only open, answered,
    decided tickets act within the next pass.
    """
    if state != "open":
        return None
    if iface.NEEDS_DECISION in (labels or ()):
        return None
    body = find_answer(comments, marker)
    if body is None:
        return None
    if wants_close(chosen_option(body)):
        return "close"
    return "resume"


def stale_answered(items, comments_by_key, *, now, max_age_s):
    """Answered tickets still open past the attention window. Pure.

    One `(repo, number)` per open ticket without `needs-decision`
    whose newest maintainer answer is on file and whose
    `tracker_updated_at` is older than `max_age_s` behind `now`: the
    drive settles answers within one pass, so only a refused close or
    resume ages here. Unreadable ages or windows never flag; a missing
    comments map settles nothing. Sorted by ref.
    """
    import math as _math

    if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)):
        return []
    if not _math.isfinite(max_age_s) or max_age_s <= 0:
        return []
    try:
        moment = float(now)
    except (TypeError, ValueError):
        return []
    found = []
    for item in items or ():
        if getattr(item, "state", "open") != "open":
            continue
        labels = tuple(getattr(item, "labels", None) or ())
        if iface.NEEDS_DECISION in labels:
            continue
        key = (item.repo, item.number)
        if comments_by_key is None or key not in comments_by_key:
            continue
        comments = comments_by_key[key]
        if comments is None:
            continue
        marker = marker_line(item.repo, item.number)
        if find_answer(comments, marker) is None:
            continue
        updated = getattr(item, "tracker_updated_at", None)
        if isinstance(updated, bool) or not isinstance(updated, (int, float)):
            continue
        if moment - float(updated) <= max_age_s:
            continue
        found.append(key)
    return sorted(found)


def answer(
    *,
    repo,
    tracker_repo,
    number,
    option=None,
    message=None,
    confirm=False,
    discuss=False,
    tracker,
):
    """Answer one ticket: comment, label removal. Returns `AnswerResult`.

    `repo` names the entry for messages; `tracker_repo` is the tracker's
    `owner/name`. `option` is the 1-based Options-block number and
    `message` the free-text note; at least one is required, except a
    `discuss` post which may carry no text at all. A `discuss` post
    writes under the question marker and keeps `needs-decision` so the
    ticket still waits; an answer writes under the answer marker and
    removes the label. A retry that finds its marker returns `Already`
    (replaying the label removal for an answer, leaving labels alone
    for a question), even when `needs-decision` already left; only a
    ticket with no marker and no `needs-decision` is a `Refused`. A
    risky label without `confirm` is a `UsageError`. A `TrackerError`
    propagates to the caller (exit 3 at the CLI). The next `korapy
    sync` refreshes the ticket from these writes.
    """
    if option is not None and (isinstance(option, bool) or not isinstance(option, int)):
        raise UsageError(f"korapy answer needs an option number, got {option!r}")
    if option is not None and option < 1:
        raise UsageError(f"korapy answer needs an option number, got {option!r}")
    cleaned = needsyou.clean_text(message) if message is not None else None
    if cleaned is not None and not cleaned.strip():
        raise UsageError("korapy answer needs non-empty text for -m/--message")
    note = cleaned.strip() if cleaned is not None else None
    if option is None and note is None and not discuss:
        raise UsageError("korapy answer needs an option number or -m/--message")
    item = tracker.item(tracker_repo, number)
    bodies = tracker.comments(tracker_repo, number)
    marker = (
        question_marker_line(tracker_repo, number) if discuss else marker_line(tracker_repo, number)
    )
    if _already_answered(bodies, marker):
        if discuss:
            # A question stays open until an answer lands after it:
            # asking again while one is open says so, and only a
            # question answered since (an answer marker newer than
            # the open question) posts anew.
            asked_at = _last_marker_index(bodies, marker)
            answered_at = _last_marker_index(bodies, marker_line(tracker_repo, number))
            if answered_at is None or (asked_at is not None and asked_at > answered_at):
                return AnswerResult(marker, True)
        else:
            tracker.remove_label(tracker_repo, number, iface.NEEDS_DECISION)
            return AnswerResult(marker, True)
    labels = list(getattr(item, "labels", None) or ())
    if iface.NEEDS_DECISION not in labels:
        raise Refused(f"{repo}#{number}: no {iface.NEEDS_DECISION} label, nothing to do")
    risky = _risky(labels)
    if risky and not confirm:
        names = ", ".join(sorted({str(name).lower() for name in risky}))
        raise UsageError(f"{repo}#{number} carries {names}: pass --confirm to answer it")
    parsed, _problems = needsyou.parse_options(getattr(item, "body", ""), *bodies)
    chosen, total = None, None
    if option is not None:
        if not parsed:
            raise UsageError(
                f"{repo}#{number} carries no readable Options: block to pick option {option} from"
            )
        match = next((entry for entry in parsed if entry["number"] == option), None)
        if match is None:
            raise UsageError(
                f"{repo}#{number} has {len(parsed)} option(s): option {option} is outside them"
            )
        chosen, total = match["text"], len(parsed)
    tracker.comment(
        tracker_repo,
        number,
        comment_body(marker=marker, chosen=chosen, option=option, total=total, note=note),
    )
    if not discuss:
        tracker.remove_label(tracker_repo, number, iface.NEEDS_DECISION)
    return AnswerResult(marker, False)
