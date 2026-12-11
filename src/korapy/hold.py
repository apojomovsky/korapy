"""The hold predicate every resume path checks before reviving an agent.

A resume is the most disruptive touch there is (a revived agent runs
builds and tests on the host, the very reason the maintainer holds a ticket),
so every path that can revive an agent asks this module first.

Two readings, one rule:

- ``labels_held(labels, hold_label)`` for a label list already in hand:
  pure.
- ``reason(read_labels, ref, linked, hold_label=...)`` for the live
  re-check at apply time: the ticket's labels, then each linked PR's.
  It fails closed: a label read that raises, or returns anything other
  than a list of strings, is a hold ("unreadable"), never a pass.
  A rate-limited or flaky read therefore pauses the resume until the
  labels read again, instead of reviving a ticket whose hold it could
  not see.

Label reads stay behind the injected ``read_labels(kind, repo, number)``
seam, so this module never calls out to a tracker or forge itself.
"""

import math

from korapy import settings
from korapy import tracker

#: Label that marks a ticket as held for the maintainer: the shared
#: `tracker.HOLD_LABEL` fact, never a second literal. It is also the
#: `board.hold_label` default registered below; readers of the
#: configured value resolve the setting, readers of the default read
#: this name.
HOLD_LABEL = tracker.HOLD_LABEL

#: Seconds a held ticket may sit unchanged before the attention rows name
#: it. The store records no hold start, so idle `tracker_updated_at`
#: stands in for held time (see `attention`).
DEFAULT_HOLD_MAX_AGE_S = 14 * 86400

settings.register(
    "board.hold_label", str, HOLD_LABEL, "label that holds a ticket for the maintainer"
)
settings.register(
    "board.hold_max_age_s",
    int,
    DEFAULT_HOLD_MAX_AGE_S,
    "seconds a held ticket may sit unchanged before the attention rows name it",
)


def labels_held(labels, hold_label=HOLD_LABEL):
    """Whether a label collection carries the hold. Pure."""
    return any(name == hold_label for name in labels or ())


def window_or_default(max_age_s):
    """The hold window in seconds, or the default when unreadable, non-finite, or non-positive. Pure.

    The one normalization every attention layer shares: the snapshot
    collector, the dashboard derivation and `attention` below all read
    the same window for one setting value, so a misconfigured window
    names long-held tickets past the default instead of reading quiet
    in one layer and unknown in another.
    """
    if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)):
        return DEFAULT_HOLD_MAX_AGE_S
    if not math.isfinite(max_age_s) or max_age_s <= 0:
        return DEFAULT_HOLD_MAX_AGE_S
    return max_age_s


def attention(items, *, hold_label=HOLD_LABEL, max_age_s=DEFAULT_HOLD_MAX_AGE_S, now=None):
    """Open held rows needing attention: high-priority held, and long-held. Pure.

    `items` are plain dicts with `repo`, `number`, `labels`, `priority`,
    `extra` and `tracker_updated_at`; malformed rows are skipped. The
    priority read is the one class: the board rank in `extra` wins,
    else the label-derived `priority` column, else the bare `low`
    label, through the one resolver in `tracker`, so a board-rank-only
    high ticket flags like a labeled one.
    A held row carrying priority `"high"` or above flags at once; any
    other held row flags when its `tracker_updated_at` is older than
    `max_age_s` (the store records no hold start, so idle time stands
    in for held time), and an unreadable timestamp never flags. A row
    both high and old reads `"priority high"`. Returns `{"ref",
    "reason"}` dicts sorted by ref. An unreadable `max_age_s` reads as
    the default window (see `window_or_default`); a zero, negative, NaN,
    or infinite window reads as the default too. Without `now` only the
    high-priority rows flag.
    """
    from korapy import tracker

    max_age_s = window_or_default(max_age_s)
    bar = tracker.PRIORITIES.index("high")
    clock = None
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        clock = now
    found = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        repo = item.get("repo")
        number = item.get("number")
        labels = item.get("labels")
        if (
            not isinstance(repo, str)
            or not repo
            or isinstance(number, bool)
            or not isinstance(number, int)
            or not isinstance(labels, list)
            or not all(isinstance(name, str) for name in labels)
        ):
            continue
        if not labels_held(labels, hold_label):
            continue
        label_priority = item.get("priority")
        if not isinstance(label_priority, str):
            label_priority = ""
        priority = tracker.priority_class(labels, label_priority, item.get("extra"))
        if priority in tracker.PRIORITIES and tracker.PRIORITIES.index(priority) <= bar:
            found.append({"ref": f"{repo}#{number}", "reason": f"priority {priority}"})
            continue
        updated = item.get("tracker_updated_at")
        if (
            clock is not None
            and isinstance(updated, (int, float))
            and not isinstance(updated, bool)
            and clock - updated > max_age_s
        ):
            days = int((clock - updated) // 86400)
            found.append({"ref": f"{repo}#{number}", "reason": f"held {days} days"})
    found.sort(key=lambda row: row["ref"])
    return found


def reason(read_labels, ref, linked=(), *, hold_label=HOLD_LABEL):
    """Why ``ref`` must not be resumed, or None when it is free to resume.

    ``read_labels(kind, repo, number)`` returns a list of label names
    (``kind`` is ``"issue"`` for the ticket, ``"pr"`` for linked
    pulls) and may raise. ``ref`` is a ``(repo, number)`` pair;
    ``linked`` holds further ``(repo, number)`` pairs for the pull
    requests a resume acts on, deduplicated. The text names the ticket
    and the label, so a skip entry reads the same on every path.
    """
    try:
        ticket_repo, ticket_number = ref
    except (TypeError, ValueError):
        return (
            f"{ref!r}: {hold_label} unreadable "
            "(unparseable ticket ref): no resume "
            "until the labels read again"
        )
    ticket = f"{ticket_repo}#{ticket_number}"
    targets = [(ticket_repo, ticket_number, "issue", True)]
    seen = {(ticket_repo, ticket_number)}
    for pair in linked or ():
        try:
            repo, number = pair
        except (TypeError, ValueError):
            return (
                f"{ticket}: {hold_label} unreadable "
                f"(unparseable linked ref {pair!r}): no resume "
                "until the labels read again"
            )
        if (repo, number) in seen:
            continue
        seen.add((repo, number))
        targets.append((repo, number, "pr", False))
    for repo, number, kind, is_ticket in targets:
        try:
            labels = read_labels(kind, repo, number)
        except Exception as err:
            return (
                f"{ticket}: {hold_label} unreadable on {repo}#{number} "
                f"({err}): no resume until the labels read again"
            )
        if not isinstance(labels, list) or any(not isinstance(name, str) for name in labels):
            return (
                f"{ticket}: {hold_label} unreadable on {repo}#{number} "
                f"(labels returned {labels!r}): no resume "
                "until the labels read again"
            )
        if labels_held(labels, hold_label):
            where = "" if is_ticket else f" on {repo}#{number}"
            return f"{ticket} carries {hold_label}{where}: held for the maintainer, no resume"
    return None
