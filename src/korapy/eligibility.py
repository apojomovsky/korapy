"""Project eligibility: which tickets each project wants started.

Each registered project names an entry point in its `projects.d` file::

    eligibility = "blue_policy:eligible"

On every dispatch pass korapy loads that entry point once per project
and calls it as ``eligible(rows, *, now)``. The function is pure by
contract: korapy supplies everything as arguments, including `now`, so
no tracker, forge, network, clock or settings access happens inside.
Policy code runs in-process as a korapy library, so only trust policy
modules the host operator trusts; a policy that needs the outside
world is a configuration error in that project, never a new seam.

The entry is either a dotted ``module:function`` name or a
``path/to/policy.py:function`` file path. Korapy's callers pass the
project's registered ops root as `base`: a relative file path
resolves against that root rather than the process working directory,
and a dotted module imports with that root first on the import search
path, so a policy file sitting beside `korapy.toml` needs no
installation and the same entry loads from a shell and under a unit.
The previous search path is restored before returning, also on
failure. When the same module name exists both in the ops root and
elsewhere, the ops root's copy wins; `LoadedPolicy.source` records
which file was loaded.
A project without the entry registers no candidates; loading failures
are configuration errors (exit 4) naming the project and the entry,
blocking only that project.
"""

import importlib
import importlib.util
import inspect
import math
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from korapy import accounts, admission, board, tracker

#: The request kinds a policy may return (section 2 of `04-dispatch-loop.md`):
#: every dispatch kind admission knows.
#: `research` starts a research ticket with the research worker prompt;
#: it claims and launches like `start` but finishes as a Findings
#: comment, never a pull request.
KINDS = admission.KINDS


class EligibilityError(ValueError):
    """A policy entry is unusable or a policy answer is invalid (exit 4)."""

    exit_code = 4


@dataclass(frozen=True)
class LinkedPull:
    """One pull request linked to a ticket, as plain data.

    `updated_at` is the tracker's last-update time for the pull, as
    epoch seconds. `merged_at` is when the pull merged, else 0.0; the
    gate scopes a merged pull against the merge time, falling back to
    `updated_at` only when the listing carries no merge time. Both
    default to zero for rows built without a tracker read. `author`
    is the pull's login and `from_fork` whether its branch lives in a
    fork; an unknown author reads as an outside one.
    """

    number: int
    state: str = ""
    checks: str = ""
    review: str = ""
    updated_at: float = 0.0
    merged_at: float = 0.0
    author: str = ""
    from_fork: bool = False


@dataclass(frozen=True)
class TicketRow:
    """One ticket as the policy sees it: frozen plain data from the store.

    `extra` carries the board concepts (priority, area, pool, blocked-by
    refs and the like); it defaults to None and reads as {} so label-only
    rows are unchanged. `pulls` carries the ticket's linked pull requests
    from the tracker (None when that read failed, so readers fail closed);
    it defaults to () for rows built without a tracker read, such as plans.
    `pulls_error` carries the first error that read reported for the
    ticket, so skips can name the cause; it defaults to empty.
    `claimed_at` is the current claim's start time as epoch seconds,
    None when the ticket is unclaimed or the pass did not read claims;
    the merged-pull check scopes old merges against it. `board_review`
    is whether the board's recorded Status verdict says in review: the
    card carried an open linked pull at the last sync, so a pulls-less
    pass (a plan, which never contacts the tracker) still refuses a
    fresh start on it instead of starting blind; it defaults to False.
    """

    repo: str
    number: int
    # Odd tracker data reads as empty (tested in `OddDataTest`): readers
    # normalize both with an `isinstance` check, never a guess.
    title: str | None = ""
    labels: tuple | None = ()
    priority: str = ""
    state: str = "open"
    agent: str = ""
    status: str = ""
    external: bool = False
    pulls: tuple | None = ()
    pulls_error: str = ""
    claimed_at: float | None = None
    board_review: bool = False
    extra: Mapping[str, object] | None = None

    def __post_init__(self) -> None:
        extra = self.extra
        if isinstance(extra, Mapping):
            object.__setattr__(self, "extra", dict(extra))
        else:
            object.__setattr__(self, "extra", {})


def claim_starts(store, items):
    """``{(repo, number): claim start}`` for the items. One query each.

    The one builder of the claim-start map the rows carry: the store
    keeps claims outside the items, and `claim_of` is its one resolver
    for them. Unclaimed items map to None, which reads the same as
    missing: no current claim. A store failure raises, and the caller
    fails the pass instead of gating blind.
    """
    starts = {}
    for item in items or ():
        claim = store.claim_of(item.repo, item.number)
        starts[(item.repo, item.number)] = claim.claimed_at if claim is not None else None
    return starts


def merged_in_scope(pull, claimed_at):
    """Whether one linked pull is an in-scope merge. Pure.

    The one merged-scope rule the dispatch gate and the board Status
    step share: a pull merged since the ticket's current claim start
    means the work landed during this round; a ticket with no claim
    reads the same way. A pull merged before the claim start reads as
    landed-before-this-round (a reopened ticket picked up again), so
    it is out of scope. A merge at exactly the claim start, or with
    no readable time, is in scope, failing closed without an ordering
    proof. The scope reads the merge time (`merged_at`), falling back
    to the last-update time (`updated_at`) only when the listing
    carries no merge time, so a comment on a long-merged pull never
    re-arms the scope. A pull not merged is never in scope.
    """
    if getattr(pull, "state", "") != "merged":
        return False
    if claimed_at is None:
        return True
    merged_at = getattr(pull, "merged_at", 0.0)
    if not isinstance(merged_at, (int, float)) or merged_at <= 0:
        merged_at = getattr(pull, "updated_at", 0.0)
    if not isinstance(merged_at, (int, float)) or merged_at >= claimed_at:
        return True
    return False


def open_pulls(pulls) -> list:
    """The open pull requests among a row's linked pulls, in order. Pure.

    The one open-pull rule behind the gate, the area lock, the review
    and merge steps and the sweeps. Unreadable pulls (None) read as
    none open here; readers that must fail closed check None first.
    """
    return [pull for pull in pulls or () if getattr(pull, "state", "") == "open"]


def merged_pull(row: TicketRow):
    """The row's first in-scope merged linked pull, else None. Pure.

    A pull merged since the ticket's current claim start means the
    work landed during this round, so no new round starts on it,
    whatever else the row says; a ticket with no claim withdraws the
    same way. A pull merged before the claim start reads as
    landed-before-this-round (a reopened ticket picked up again), so
    it does not withdraw; a merge at exactly the claim start, or
    with no readable time, withdraws, failing closed without an
    ordering proof. The scope reads the merge time (`merged_at`),
    falling back to the last-update time (`updated_at`) only when
    the listing carries no merge time, so a comment on a long-merged
    pull never re-arms the withdrawal. The first in-scope merge is
    named, so the reason stays stable. A pull closed without merging
    is not merged: the ticket still needs its round. Unreadable pulls
    (None) read as no merged pull; readers refuse those rows on their
    own check.
    """
    claimed_at = getattr(row, "claimed_at", None)
    for pull in row.pulls or ():
        if merged_in_scope(pull, claimed_at):
            return pull
    return None


#: How far back the merged-pull listing pages with no older live
#: claim behind the tickets, in days. The cutoff reads as the older
#: of the oldest live claim start and this horizon behind the pass's
#: ``now``, so a merge newer than a live claim lists even when the
#: claim is older than the horizon, except merges older than the
#: hard maximum. The one bound behind both the dispatch gate and the
#: board Status step, so the two list the same merged pulls.
MERGED_SINCE_HORIZON_DAYS = 30

#: How far back the merged-pull listing ever pages, in days. A stale
#: claim older than this would page through history every pass: the
#: cutoff never reaches past this maximum behind the pass's ``now``.
MERGED_SINCE_MAX_DAYS = 365


def merged_since_for(repo, numbers, claims_by_key, *, now: float) -> float:
    """The closed-pull listing cutoff for these tickets. Pure.

    The one bound the dispatch gate and the board Status step share:
    the cutoff reads as the older of the oldest live claim start
    behind the tickets and the horizon behind the pass, so a merge
    newer than a live claim lists (except merges older than the hard
    maximum; a merge older than every live claim, which the
    merged-pull scope could never fire on, costs no pages); a repo
    with no live claim falls back to the
    horizon behind the pass, so an unclaimed ticket whose pull
    merged recently still lists that merge instead of starting a
    fresh round on landed work. The cutoff never reaches past the
    hard maximum behind the pass, so a stale claim cannot make the
    read unbounded. ``now`` carries the pass time and is required:
    a missing pass time raises ``TypeError`` instead of paging
    history without a bound.
    """
    # Defense in depth against untyped callers passing None despite
    # the annotation: fail closed instead of paging history unbounded.
    if now is None:
        raise TypeError("merged_since_for needs the pass time: no bound without now")
    starts = []
    for number in numbers:
        if claims_by_key is None:
            continue
        claimed_at = claims_by_key.get((repo, number))
        if isinstance(claimed_at, (int, float)) and not isinstance(claimed_at, bool):
            starts.append(claimed_at)
    if not starts:
        return now - MERGED_SINCE_HORIZON_DAYS * 86400
    oldest = min(starts)
    return max(
        min(oldest, now - MERGED_SINCE_HORIZON_DAYS * 86400),
        now - MERGED_SINCE_MAX_DAYS * 86400,
    )


def area_paths(labels, *, prefix: str) -> tuple:
    """The area paths a label list names under `prefix`. Pure.

    An area is a label with the prefix whose suffix past it is a
    non-empty `:`-separated path with no empty segment: with prefix
    `"area:"` the label `area:ci:suite` names the path
    `("ci", "suite")`. Matching is exact and case sensitive, like
    labels everywhere. A bare prefix, or a suffix carrying an empty
    segment (for example `area::x`), names no area and is ignored.
    An empty prefix names nothing, so the lock stays off. Only
    labels are read: a board `area` field never counts.
    """
    if not prefix:
        return ()
    found = []
    for label in labels or ():
        if not isinstance(label, str) or not label.startswith(prefix):
            continue
        suffix = label[len(prefix) :]
        if not suffix:
            continue
        parts = tuple(suffix.split(":"))
        if any(part == "" for part in parts):
            continue
        found.append(parts)
    return tuple(found)


def _areas_overlap(first: tuple, second: tuple) -> bool:
    """Whether two area paths overlap: equal or one a strict prefix. Pure."""
    length = min(len(first), len(second))
    return first[:length] == second[:length]


def area_hold(candidate: TicketRow, rows, *, prefix: str, hold_until_merged: bool = True):
    """The blocking area path for `candidate`, else None. Pure.

    A row holds its areas while it proves live work: a non-empty
    `agent` claim (managed or foreign), or an open linked pull when
    `hold_until_merged` is true. Only open rows hold: a closed ticket
    releases its areas at once, so closing frees the slot without
    waiting for the claim or the pull to clear. Unreadable pulls
    (None) count as PR-held when `hold_until_merged` is true, failing
    closed; the gate's fail-open option sits above this helper. The
    candidate's own row never blocks itself. Two areas overlap when
    their paths are equal or one is a strict path prefix of the other,
    so a parent-area ticket blocks every child area and a busy child
    blocks the parent, never siblings. The returned string is the
    candidate's blocked area, joined with the fixed `":"` separator.
    """
    if not prefix:
        return None
    candidate_areas = area_paths(candidate.labels, prefix=prefix)
    if not candidate_areas:
        return None
    for holder in rows or ():
        if holder.repo == candidate.repo and holder.number == candidate.number:
            continue
        if getattr(holder, "state", "open") != "open":
            continue
        holds = bool(getattr(holder, "agent", "") or "")
        if not holds and hold_until_merged:
            pulls = getattr(holder, "pulls", ())
            if pulls is None:
                holds = True
            else:
                try:
                    holds = bool(open_pulls(pulls))
                except TypeError:
                    holds = False
        if not holds:
            continue
        for candidate_area in candidate_areas:
            for holder_area in area_paths(getattr(holder, "labels", ()), prefix=prefix):
                if _areas_overlap(candidate_area, holder_area):
                    return ":".join(candidate_area)
    return None


def area_limit(area: tuple, *, cap: int = 1, caps=None, prefix: str = "") -> int:
    """The worker limit for one candidate area path. Pure.

    `area` is one path from `area_paths` (for example `("ci", "suite")`);
    `cap` is the project default and `caps` maps full area labels (for
    example `"area:ci"`) to per-area overrides. The longest override
    that equals or prefixes the area wins, so a parent override covers
    its children unless a child overrides it; with no match the
    default wins. An empty prefix reads the default: without the lock
    there are no limits to resolve.
    """
    if not prefix:
        return cap
    best = None
    for label, limit in (caps or {}).items():
        paths = area_paths([label], prefix=prefix)
        if not paths:
            continue
        override = paths[0]
        if len(override) <= len(area) and tuple(area[: len(override)]) == override:
            if best is None or len(override) > len(best[0]):
                best = (override, limit)
    if best is None:
        return cap
    return best[1]


def drain_block(candidate_areas, candidate_priority, waiters):
    """The drain hit for a start candidate, else None. Pure.

    `candidate_areas` are the candidate's paths from `area_paths` and
    `waiters` are `(areas, priority, ref)` triples for the tickets
    already refused on their area limit this pass. A waiter with a
    strictly higher priority rank drains a candidate whose area
    overlaps the waiter's: the loop starts no lower-priority ticket
    while the higher one waits. `priority:urgent` never participates
    on either side: urgent tickets stay the maintainers' own. Equal
    ranks never drain. Returns `(area, waiter ref, waiter priority)`
    for the highest-ranked overlapping waiter, naming the candidate's
    overlapping area; ties keep the earliest waiter.
    """
    if candidate_priority == "urgent":
        return None
    rank = tracker.priority_rank(candidate_priority)
    best = None
    for waiter_areas, waiter_priority, waiter_ref in waiters or ():
        if waiter_priority == "urgent":
            continue
        waiter_rank = tracker.priority_rank(waiter_priority)
        if waiter_rank <= rank:
            continue
        for candidate_area in candidate_areas or ():
            for waiter_area in waiter_areas or ():
                if _areas_overlap(candidate_area, waiter_area):
                    if best is None or waiter_rank > best[0]:
                        best = (
                            waiter_rank,
                            ":".join(candidate_area),
                            waiter_ref,
                            waiter_priority,
                        )
    if best is None:
        return None
    return (best[1], best[2], best[3])


@dataclass(frozen=True)
class StartRequest:
    """One ticket the policy wants worked on, with its dispatch kind.

    `weight` orders within the project only: heaviest first, ties by
    `(repo, number)`. Later passes re-read live state before every
    start, so a request is a wish, never a reservation.
    """

    repo: str
    number: int
    kind: str
    weight: float = 0.0


def row_from_item(
    item: board.Item,
    *,
    pulls: tuple | None = (),
    pulls_error: str = "",
    claimed_at: float | None = None,
    board_review: bool = False,
) -> TicketRow:
    """The policy view of one board store item. Pure.

    `pulls` is the ticket's linked pull requests from the tracker (None
    when that read failed, so readers fail closed); the store carries
    no pull rows, so callers pass what the pass read. `pulls_error` is
    the first error that read reported for the ticket, so skips can name
    the cause. `claimed_at` is the current claim's start time, passed
    beside the item because the store keeps claims outside the item;
    None reads as unclaimed. `board_review` is the recorded Status
    verdict beside the item (the store keeps Status records outside the
    item too); True reads as an open linked pull at the last sync, so
    pulls-less rows still refuse a fresh start. Board concepts ride
    along in extra, copied on read so no two rows share one dict; a
    missing value reads as carrying nothing.
    """
    return TicketRow(
        repo=item.repo,
        number=item.number,
        title=item.title,
        labels=tuple(item.labels or ()),
        priority=tracker.priority_class(list(item.labels or ()), item.priority, item.extra),
        state=item.state,
        agent=item.agent,
        status=item.status,
        external=item.external,
        pulls=pulls,
        pulls_error=pulls_error,
        claimed_at=claimed_at,
        board_review=board_review,
        extra=dict(item.extra) if isinstance(item.extra, dict) else {},
    )


def rows_from_items(
    items: Sequence[board.Item],
    *,
    pulls_by_key: Mapping[tuple[str, int], tuple | None] | None = None,
    pulls_errors: Mapping[tuple[str, int], str] | None = None,
    claims_by_key: Mapping[tuple[str, int], float | None] | None = None,
    review_by_key: Mapping[tuple[str, int], bool] | None = None,
) -> list[TicketRow]:
    """The policy view of every given item, in the given order. Pure.

    `pulls_by_key` maps (repo, number) to the linked pulls the pass
    read through the tracker (None marks an unreadable ticket); a
    ticket missing from the map reads as carrying no pulls. With no
    map every row reads empty, which is what plans build: they never
    contact the tracker. `pulls_errors` maps (repo, number) to the
    first error that read reported, so skips can name the cause; a
    ticket missing from it reads as reporting none. `claims_by_key`
    maps (repo, number) to the current claim's start time; a ticket
    missing from it reads as unclaimed. `review_by_key` maps (repo,
    number) to the recorded board review verdict; a ticket missing
    from it, or no map at all, reads as no recorded review.
    """
    rows = []
    for item in items:
        pulls: tuple | None = ()
        pulls_error = ""
        claimed_at: float | None = None
        board_review = False
        if pulls_by_key is not None:
            pulls = pulls_by_key.get((item.repo, item.number), ())
        if pulls_errors is not None:
            pulls_error = pulls_errors.get((item.repo, item.number), "")
        if claims_by_key is not None:
            claimed_at = claims_by_key.get((item.repo, item.number))
        if review_by_key is not None:
            board_review = bool(review_by_key.get((item.repo, item.number), False))
        rows.append(
            row_from_item(
                item,
                pulls=pulls,
                pulls_error=pulls_error,
                claimed_at=claimed_at,
                board_review=board_review,
            )
        )
    return rows


def _module_files(module: Any) -> list[str]:
    """The files a cached module loaded from: its file plus package dirs."""
    files = []
    file = getattr(module, "__file__", None)
    if isinstance(file, str) and file:
        files.append(file)
    try:
        locations = list(getattr(module, "__path__", None) or [])
    except TypeError:
        locations = []
    files.extend(entry for entry in locations if isinstance(entry, str) and entry)
    return files


def _under_root(path: str, root: str) -> bool:
    """Whether `path` is the root itself or something inside it."""
    real = os.path.realpath(path)
    return real == root or real.startswith(root + os.sep)


def _root_provides(root: str, name: str) -> bool:
    """Whether the ops root holds the top-level package or module `name`.

    A bare directory counts: a namespace package (no `__init__.py`)
    is still a copy the root provides, so it evicts a cached copy
    like a regular one instead of silently keeping it.
    """
    package = os.path.join(root, *name.split("."))
    return (
        os.path.isfile(package + ".py")
        or os.path.isfile(os.path.join(package, "__init__.py"))
        or os.path.isdir(package)
    )


def _import_dotted(head: str, *, entry: str, project: str, base: str | None = None) -> Any:
    """The module `head` names, with the ops root first when `base` is given.

    The import runs through the shared import-path helper accounts uses
    for readers, so prepending and restoring happen in exactly one
    place. Prepending (never appending) keeps an ops-root copy winning
    over an installed copy of the same name. The module cache does not
    consult that path, so with an ops root the cached entries for the
    module (and an ancestor package the root provides) whose files live
    elsewhere are set aside before importing and put back afterwards:
    one project's policy cannot leak into the next project's load, and
    a name imported earlier still resolves to the ops root's copy.
    When the root provides the name but the import still resolves
    elsewhere (a regular package always beats the root's namespace
    copy, whatever the path order), that is a configuration error
    naming the project and the entry, never a quiet wrong policy.
    """
    dirs = [base] if base else []
    with accounts.with_reader_path(dirs):
        if not base:
            try:
                return importlib.import_module(head)
            except Exception as err:
                raise EligibilityError(
                    f"project {project}: eligibility {entry!r} does not import: {err}"
                ) from None
        root = os.path.realpath(base)
        saved: dict[str, Any] = {}
        stashed = [
            head,
            *[".".join(head.split(".")[:depth]) for depth in range(1, len(head.split(".")))],
        ]
        for key in [name for name in stashed if name in sys.modules]:
            if key != head and not _root_provides(root, key):
                continue
            module = sys.modules[key]
            files = _module_files(module)
            if files and all(not _under_root(found, root) for found in files):
                saved[key] = module
                del sys.modules[key]
        for key in [
            name for name in list(sys.modules) if name.startswith(head + ".") and name not in saved
        ]:
            module = sys.modules[key]
            files = _module_files(module)
            if files and all(not _under_root(found, root) for found in files):
                saved[key] = module
                del sys.modules[key]
        before = set(sys.modules)
        try:
            module = importlib.import_module(head)
            loaded = _module_files(module)
            if _root_provides(root, head) and (
                not loaded or all(not _under_root(found, root) for found in loaded)
            ):
                shown = loaded[0] if loaded else "an unknown file"
                raise EligibilityError(
                    f"project {project}: eligibility {entry!r} loaded from {shown} "
                    f"instead of the ops root {root}"
                )
            return module
        except EligibilityError:
            raise
        except Exception as err:
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} does not import: {err}"
            ) from None
        finally:
            for key in [
                name
                for name in list(sys.modules)
                if (name == head or name.startswith(head + ".") or head.startswith(name + "."))
                and name not in before
                and name not in saved
            ]:
                sys.modules.pop(key, None)
            sys.modules.update(saved)


def _resolve(
    entry: str, *, project: str, base: str | None = None
) -> tuple[Callable[..., Any], str | None]:
    """The callable an entry names plus the file its module loaded from.

    Dotted or file path; never called here. `source` is the module
    file (None when the module reports none), so a shadowed name shows
    which copy won.
    """
    head, sep, attrs = entry.partition(":")
    if not sep or not head or not attrs:
        raise EligibilityError(
            f"project {project}: eligibility {entry!r} must look like "
            "module:function or path/to/policy.py:function"
        )
    if "/" in head or os.sep in head or head.endswith(".py"):
        module, source = _load_file(head, entry=entry, project=project, base=base)
        target: Any = module
    else:
        module = _import_dotted(head, entry=entry, project=project, base=base)
        source = getattr(module, "__file__", None)
        target = module
    for attr in attrs.split("."):
        try:
            target = getattr(target, attr)
        except AttributeError:
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} has no {attr!r}"
            ) from None
    if not callable(target):
        raise EligibilityError(f"project {project}: eligibility {entry!r} is not callable")
    return target, source


def _load_file(path: str, *, entry: str, project: str, base: str | None = None) -> tuple[Any, str]:
    """The module at `path` plus the absolute file it loaded from.

    A relative `path` resolves against `base`, the project's registered
    ops root; without a base it stays relative to the working directory.
    The module imports under a name derived from the path.
    """
    if base is not None and not os.path.isabs(path):
        path = os.path.join(base, path)
    if not os.path.isfile(path):
        raise EligibilityError(f"project {project}: eligibility {entry!r} has no file {path!r}")
    name = "korapy_policy_" + os.path.abspath(path).encode().hex()
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        if spec is None or spec.loader is None:
            raise EligibilityError(f"project {project}: eligibility {entry!r} cannot load {path!r}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    except Exception as err:
        raise EligibilityError(
            f"project {project}: eligibility {entry!r} does not import: {err}"
        ) from None
    return module, os.path.abspath(path)


def _accepts(func: Callable[..., Any], name: str) -> bool:
    """Whether the policy entry declares the `name` keyword. Pure.

    Policies keep the `(rows, *, now)` contract: only an entry that
    declares the keyword (like `korapy.policies:basic` declares `ready`
    and `hold_label`) receives the resolved value, so existing custom
    policies keep working and never see it. An entry declaring
    `**kwargs` accepts it the same way. An unsignaturable entry reads
    as not accepting, so it is called as before.
    """
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    if name in params and params[name].kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.VAR_KEYWORD,
    ):
        return True
    return any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())


@dataclass(frozen=True)
class LoadedPolicy:
    """One project's policy: the loaded entry plus who named it.

    `eligible(rows, *, now)` is the pure call: it runs the entry over
    the rows and returns the validated requests heaviest first. A bad
    answer is an EligibilityError naming the project and the entry.
    `source` is the file the entry's module loaded from (None when the
    module reports none), so a shadowed name shows which copy won.
    `ready` carries the project's resolved `board.ready` label and
    reaches only entries that declare it; the rest run as before.
    `hold_label` carries the resolved `board.hold_label`, or None when
    the caller resolved nothing: it reaches only entries that declare
    it, and None never reaches an entry (the policy default applies).
    """

    project: str
    entry: str
    func: Callable[..., Any] = field(compare=False)
    source: str | None = None

    def eligible(
        self,
        rows: Sequence[TicketRow],
        *,
        now: float,
        ready: str = "",
        hold_label: str | None = None,
    ) -> list[StartRequest]:
        try:
            kwargs: dict[str, Any] = {}
            if _accepts(self.func, "ready"):
                kwargs["ready"] = ready
            if hold_label is not None and _accepts(self.func, "hold_label"):
                kwargs["hold_label"] = hold_label
            found = self.func(list(rows), now=now, **kwargs)
        except EligibilityError as err:
            raise EligibilityError(
                f"project {self.project}: eligibility {self.entry!r} failed: {err}"
            ) from None
        except Exception as err:
            raise EligibilityError(
                f"project {self.project}: eligibility {self.entry!r} failed: {err}"
            ) from None
        return _ordered(found, project=self.project, entry=self.entry)


def _ordered(found: Any, *, project: str, entry: str) -> list[StartRequest]:
    """The validated requests, heaviest first, ties by (repo, number). Pure."""
    if not isinstance(found, (list, tuple)):
        raise EligibilityError(
            f"project {project}: eligibility {entry!r} must return a list, "
            f"got {type(found).__name__}"
        )
    for request in found:
        if not isinstance(request, StartRequest):
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} must return "
                f"StartRequest rows, got {type(request).__name__}"
            )
        if not isinstance(request.repo, str):
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} carries a "
                f"non-string repo {request.repo!r}"
            )
        if not isinstance(request.number, int) or isinstance(request.number, bool):
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} carries a "
                f"non-integer number {request.number!r}"
            )
        if request.kind not in KINDS:
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} names unknown kind {request.kind!r}"
            )
        if (
            not isinstance(request.weight, (int, float))
            or isinstance(request.weight, bool)
            or not math.isfinite(request.weight)
        ):
            raise EligibilityError(
                f"project {project}: eligibility {entry!r} carries a "
                f"non-finite weight {request.weight!r}"
            )
    return sorted(found, key=lambda request: (-request.weight, request.repo, request.number))


def load_policy(entry: str, *, project: str, base: str | None = None) -> LoadedPolicy:
    """The policy an entry names. Resolving imports the module but never
    calls the entry function; the module's own top-level code runs on
    import, which is the in-process trust boundary for policy code.

    `base` is the project's registered ops root: a relative file path
    resolves against it, and a dotted module imports with it first on
    the import search path (restored before returning, also on
    failure), so the ops root's copy wins over an installed one.
    `source` on the returned policy records which file the module
    loaded from. Raises EligibilityError (exit 4) naming the project
    and the entry.
    """
    func, source = _resolve(entry, project=project, base=base)
    return LoadedPolicy(project=project, entry=entry, func=func, source=source)


def check_entry(entry: str, *, project: str, base: str | None = None) -> str | None:
    """None when the entry resolves to a callable, else the error text.

    Resolving imports the module but never calls the entry function;
    the module's own top-level code runs on import. A resolver-side
    helper so health checks report a bad entry without raising.
    """
    try:
        load_policy(entry, project=project, base=base)
    except EligibilityError as err:
        return str(err)
    return None


class Outcome(NamedTuple):
    """One project's eligibility answer: requests, or a skip line.

    `skipped` is None on success. A project without the entry registers
    no candidates; the caller records `skipped` as the logbook line.
    """

    requests: list[StartRequest]
    skipped: str | None


def no_entry_line(project_name: str) -> str:
    """The logbook line for a project without an eligibility entry.

    Both `for_project` and the drive pass render this line, so the
    text lives here, in exactly one place.
    """
    return f"project {project_name} has no eligibility entry: skipped"


def for_project(
    project: Any,
    items: Sequence[board.Item],
    *,
    now: float,
    pulls_by_key: Mapping[tuple[str, int], tuple | None] | None = None,
    pulls_errors: Mapping[tuple[str, int], str] | None = None,
    ready: str = "",
    hold_label: str | None = None,
) -> Outcome:
    """One project's ordered requests over these store items.

    `pulls_by_key` maps (repo, number) to the linked pulls the pass
    read through the tracker, so the policy and the gate read the
    same row pulls; with none every row reads empty. `pulls_errors`
    maps (repo, number) to the first error that read reported, so the
    rows carry the cause with them. `ready` is the project's resolved
    `board.ready` label, forwarded only to entries that declare it.
    `hold_label` is the resolved `board.hold_label`, or None when the
    caller resolved nothing, forwarded only to entries that declare
    it. Raises EligibilityError (exit 4, naming the project and the
    entry) when the entry does not load or the answer is invalid.
    Blocks only this project: the caller moves on to the next one.
    """
    if not project.eligibility:
        return Outcome([], no_entry_line(project.name))
    policy = load_policy(project.eligibility, project=project.name, base=project.root)
    return Outcome(
        policy.eligible(
            rows_from_items(items, pulls_by_key=pulls_by_key, pulls_errors=pulls_errors),
            now=now,
            ready=ready,
            hold_label=hold_label,
        ),
        None,
    )
