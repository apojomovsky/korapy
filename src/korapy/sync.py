"""Feed the board store from the tracker: incremental sync, resync, audit.

The store holds the rows; this module fills them. Writing back to the
tracker (the mirror pass over the outbox) lives elsewhere. Every
function tolerates a ``TrackerError`` per tracker call: partial
progress is kept, the error is reported, and the cursor never advances
past what was applied. A corrupt stored row (or an unusable reading)
never aborts the pass either: it is reported in ``store_errors`` and
the pass moves on, so callers can bucket store corruption toward exit
4 while tracker failures stay exit 3. A read the tracker answers with
a validation rejection is refused, not unreachable: it is reported in
``refused`` toward exit 1, and the repo keeps its cursor.
"""

import sqlite3
from typing import Iterator, NamedTuple

from korapy import board, boardsweep, boardstatus, eligibility, hold, settings, tracker as iface
from korapy.github.board import (
    UNKNOWN_BOARD_ITEM,
    BoardSchema,
    FieldDef,
    refused_add_target,
)

settings.register(
    "tracker.repo", str, "", "tracker repository as owner/name (default: the clone's origin)"
)
settings.register(
    "tracker.operators",
    list,
    [],
    "tracker logins treated as operators (default: the repository owner only)",
)
settings.register(
    "tracker.variant", str, "labels", "tracker source: labels or board (default: labels)"
)
settings.register("board.poll_pages", int, 5, "board poll page cap per pass (default: small)")
settings.register(
    "board.add_per_pass",
    int,
    20,
    "missing board issues added per repo per pass (default: 20; 0 or less adopts nothing)",
)
settings.register(
    "board.status_per_pass",
    int,
    20,
    "board Status writes per repo per pass (default: 20; 0 or less syncs nothing)",
)
settings.register(
    "board.drift_max_age_s",
    int,
    600,
    "seconds a card may stay out of step with its issue before the doctor fails the repo",
)
settings.register(
    "board.schema_max_age_s",
    int,
    3600,
    "seconds before the board step refreshes the cached board schema",
)
settings.register(
    "board.item_max_age_s",
    int,
    300,
    "seconds before a freshness-gated read re-reads a board row live",
)

#: Agent-id namespaces never adopted from tracker labels: ids the
#: dispatch loop mints. A label carrying one stays unadopted and is
#: reported, so a foreign label can never read as a managed holder.
#: Mirrors `drive.MANAGED_PREFIX` (the loop owns that namespace; this
#: module sits below it, so the value is repeated here and a test pins
#: the copies).
RESERVED_AGENT_PREFIXES = ("drive-",)

#: Default cap on the GitHub calls the Status step spends listing open
#: pull requests per repo per pass. Mirrors `drive.DEFAULT_PULLS_MAX_CALLS`
#: (the loop owns that budget; this module sits below it, so the value is
#: repeated here and a test pins the copies).
DEFAULT_PULLS_MAX_CALLS = 20

#: Default rows the rolling audit re-reads per repo per pass, after a
#: clean feed step. The store enumerates oldest-verified first, so every
#: pass heals the rows the feed skipped longest ago; a failed feed step
#: skips the audit, so an unreachable tracker costs no extra calls. The
#: `sync.audit_per_pass` host setting owns this budget: 0 or less
#: disables the rolling audit.
AUDIT_PER_PASS = 5

settings.register(
    "sync.audit_per_pass",
    int,
    AUDIT_PER_PASS,
    "rolling audit rows re-read per repo per pass (default: 5; 0 or less disables the rolling audit)",
)

#: Seconds a refused board write stays set aside before the next retry.
#: A stuck add or Status write counts once against the pass budget, then
#: cools: while cooling the step skips it without attempting or counting
#: it, so new issues stop queueing behind items the board cannot take.
#: The sweep runs uncapped and ignores the cool-down, fixing everything
#: in one run.
BOARD_ADD_COOLDOWN_S = 3600.0


def rolling_audit_limit(root=None) -> int:
    """One pass's rolling-audit cap: the `sync.audit_per_pass` setting.

    `root` adds the ops root's project file to the host setting;
    without one only the host setting resolves. A broken setting
    raises `settings.SettingsError`, so callers fail the pass as a
    configuration error instead of silently changing the budget. The
    fail-fast is deliberate, not an oversight: settings resolve
    atomically, so one broken value fails every settings load and a
    per-site fallback to `AUDIT_PER_PASS` could not keep any pass
    alive past its next load; the typo surfaces once, named, at exit
    4. Callers report the error instead of raising past their caller.
    """
    return settings.load(root=root)["sync.audit_per_pass"]


def schema_max_age_limit(root=None) -> int:
    """How long a cached board schema stays fresh: `board.schema_max_age_s`.

    `root` adds the ops root's project file to the host setting;
    without one only the host setting resolves. A broken setting
    raises `settings.SettingsError`, so callers fail the pass as a
    configuration error instead of silently refreshing every pass.
    """
    return settings.load(root=root)["board.schema_max_age_s"]


def schema_payload(schema: BoardSchema) -> dict:
    """A board schema as a JSON-able dict for the store cache. Pure."""
    return {
        "project_id": schema.project_id,
        "fields": {
            concept: {
                "id": field.id,
                "kind": field.kind,
                "options": dict(field.options),
            }
            for concept, field in schema.fields.items()
        },
    }


def schema_from_payload(payload) -> BoardSchema:
    """A cached payload dict back as a board schema, else `ValueError`. Pure.

    A corrupt cache entry reads as a miss through `cached_board_schema`,
    so the next refresh heals it, instead of failing the pass on a
    cache the live read would overwrite.
    """
    if not isinstance(payload, dict):
        raise ValueError(f"unusable board schema payload: {payload!r}")
    project_id = payload.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(f"unusable board schema payload: {payload!r}")
    raw_fields = payload.get("fields")
    if not isinstance(raw_fields, dict):
        raise ValueError(f"unusable board schema payload: {payload!r}")
    fields = {}
    for concept, raw in raw_fields.items():
        if not isinstance(raw, dict):
            raise ValueError(f"unusable board schema payload: {payload!r}")
        fid = raw.get("id")
        kind = raw.get("kind")
        options = raw.get("options", {})
        if not isinstance(fid, str) or not fid:
            raise ValueError(f"unusable board schema payload: {payload!r}")
        if kind not in ("text", "single_select"):
            raise ValueError(f"unusable board schema payload: {payload!r}")
        if not isinstance(options, dict) or not all(
            isinstance(key, str) and isinstance(value, str) for key, value in options.items()
        ):
            raise ValueError(f"unusable board schema payload: {payload!r}")
        fields[concept] = FieldDef(id=fid, kind=kind, options=dict(options))
    return BoardSchema(project_id=project_id, fields=fields)


def cached_board_schema(store, tracker, repo, *, now, max_age=None, root=None) -> BoardSchema:
    """The board schema for `repo`, reused from the store cache when fresh.

    A cached entry no older than `max_age` (None reads the
    `board.schema_max_age_s` setting: the host setting, plus the ops
    root's project file when `root` is given) costs no tracker call; a
    missing, corrupt or stale entry refreshes live and is stored for
    the next pass. A corrupt entry reads as a miss, so the refresh
    heals it. A live failure past the bound raises to the caller,
    which degrades exactly as it does today; a broken setting raises
    `settings.SettingsError`. A cache write that fails is dropped:
    the pass keeps its live schema and refreshes again next pass.
    """
    if max_age is None:
        max_age = schema_max_age_limit(root)
    try:
        hit = store.board_schema_get(repo)
    except board.StoreError:
        hit = None
    if hit is not None:
        payload, fetched_at = hit
        try:
            found = schema_from_payload(payload)
        except ValueError:
            found = None
        else:
            if _schema_fresh(fetched_at, now, max_age):
                return found
    schema = tracker.board_schema()
    try:
        store.board_schema_put(repo, schema_payload(schema), now)
    except (board.StoreError, sqlite3.Error, ValueError, TypeError):
        pass
    return schema


def _schema_fresh(fetched_at, now, max_age) -> bool:
    """Whether a cached entry stamped `fetched_at` still proves this pass fresh.

    Pure: only a real number no older than `max_age` reuses the entry,
    the way `Store.item` gates its rows on `max_age`. Anything else
    refreshes live.
    """
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return False
    return now - fetched_at <= max_age


#: The cursor name this module keeps in the store's cursor table.
CURSOR_NAME = "tracker"

#: The board cursor name: its own clock in the same cursor table, naming
#: the newest project-item timestamp applied. It is stored separately and
#: never compared with the feed cursor; each advances only on its own
#: reader's success.
BOARD_CURSOR_NAME = "board"

#: The board page token name: the opaque paging cursor to resume a board
#: poll stopped by the page cap. It lives in the same cursor table but is
#: never compared with either timestamp cursor; it is stored when a poll
#: is truncated and cleared when a poll completes.
BOARD_PAGE_NAME = "board_page"


class SyncResult(NamedTuple):
    items_seen: int  # store rows touched: applied readings, plus absent marks on resync
    cursor: str | None  # the position this step advanced (feed or board, per step)
    errors: tuple[str, ...]  # tracker/outage lines; "" never appears
    conflicts: tuple[str, ...] = ()  # resync-only: "repo#N: store=A tracker=B" where korapy wins
    store_errors: tuple[str, ...] = ()  # corrupt/unusable-row lines (exit 4, not 3)
    refused: tuple[
        str, ...
    ] = ()  # validation-rejection lines: the tracker answered (exit 1, not 3)
    read_refused: bool = False  # the feed/board read itself was refused: no row verified
    adopt_errors: tuple[
        str, ...
    ] = ()  # failed board adds, retried next pass, never counted toward an exit
    status_errors: tuple[
        str, ...
    ] = ()  # failed Status writes, retried next pass, never counted toward an exit
    adopted: tuple[str, ...] = ()  # "repo#N" the adopt step added this call
    status_written: tuple[str, ...] = ()  # "repo#N" the Status step set this call


class StatusOutcome(NamedTuple):
    written: tuple[str, ...]  # "repo#N" per card the pass set, in poll order
    errors: tuple[str, ...]  # outage lines halting the step; "" never appears
    status_errors: tuple[str, ...]  # per-card failure lines, retried next pass


def _reading(item: iface.TrackerItem) -> board.Item:
    """One tracker item as a store reading. The tracker's ``agent`` and
    ``status`` labels ride along so the upsert can settle queued writes;
    the upsert never originates korapy-owned values from them. The board
    concepts ride along in ``extra``, copied on read so no two rows share
    one dict; a missing or foreign value reads as carrying nothing."""
    return board.Item(
        repo=item.repo,
        number=item.number,
        kind=item.kind,
        title=item.title,
        body=item.body,
        state=item.state,
        author=item.author,
        labels=list(item.labels),
        priority=item.priority,
        assignees=list(item.assignees),
        url=item.url,
        tracker_updated_at=item.updated_at,
        from_fork=item.from_fork,
        agent=item.agent,
        status=item.status,
        extra=dict(item.extra) if isinstance(item.extra, dict) else {},
    )


def _store_cursor(
    store: board.Store, repo: str, cursor: str | None, *, name: str = CURSOR_NAME
) -> None:
    if cursor is not None:
        store.set_cursor(repo, name, cursor)


def sync_repo(
    store: board.Store,
    tracker: iface.Tracker,
    repo: str,
    *,
    operators,
    now: float,
    cursor: str | None,
) -> SyncResult:
    """Apply the tracker's change feed for ``repo`` since ``cursor``.

    Every returned item is upserted; the stored cursor moves to the
    next one. A feed failure keeps prior rows and the old cursor, and
    reports the error. An item whose upsert fails (a corrupt stored
    row, an unusable reading) is reported as one store error line
    naming the item and the pass moves on to the next item; the cursor
    still advances past the consumed feed, and only applied items count
    as seen. A refused read verifies nothing: the result carries
    ``read_refused`` so the caller treats the kept rows as unverified.
    """
    _seed_forks(store, tracker, repo)
    try:
        found, nxt = tracker.changes(repo, cursor)
    except iface.TrackerRejected as err:
        return SyncResult(0, cursor, (), refused=(f"{repo}: {err}",), read_refused=True)
    except iface.TrackerError as err:
        return SyncResult(0, cursor, (f"{repo}: {err}",))
    seen = 0
    store_errors: list[str] = []
    for item in found:
        try:
            store.upsert_item(_reading(item), operators=operators, now=now)
        except board.StoreError as err:
            store_errors.append(str(err))
            continue
        seen += 1
    _store_cursor(store, repo, nxt)
    return SyncResult(seen, nxt, (), store_errors=tuple(store_errors))


def _adopt_after_poll(
    reader, schema, repo, found, *, page_after, resume, now, uncapped=False, store=None
):
    """Add the tracker's missing issues to the board.

    Returns ``(added, adopt_lines, refused_lines, outage_lines)``: the
    ``repo#N`` names adopted this call, one line per failed add
    (retried after the cool-down, never counted toward an exit), the
    rejection line when the tracker answered with one, and the outage
    line when the tracker was unreachable or rate limited. The adopt
    runs only on a complete view: the poll started at the head (no
    resume token) and reached the end, so the polled items are the
    whole membership and adding cannot duplicate. A reader without an
    adopt cap (``board_adopt_limit``) skips the adopt, unless the
    sweep runs uncapped: then the cap reads as unlimited and every
    missing issue is adopted in one run. A reader with no adopt seam
    at all reports one refused line instead of crashing, so the sweep
    names the repo it cannot fix. A refused add counts once and cools:
    while cooling the item reads as already present, so it costs no
    call and no budget and the next pass spends both on new issues.
    A later success clears the set-aside. A batch rejection names no
    item, so it cools nothing on purpose: the refused line surfaces
    every pass, the missing set still counts the rows, and the doctor
    warns past the stall bound, so the stall stays loud until the
    board permission is fixed by hand. The sweep runs uncapped and
    ignores the cool-down.
    """
    limit = None if uncapped else getattr(reader, "board_adopt_limit", None)
    if limit is None and not uncapped:
        return (), (), (), ()
    if resume is not None or page_after is not None:
        return (), (), (), ()
    adopt = getattr(reader, "adopt_missing", None)
    if adopt is None:
        return (), (), (f"{repo}: the board reader has no adopt seam",), ()
    present = {(item.repo, item.number) for item in found}
    if store is not None and not uncapped:
        try:
            present |= set(store.add_cooling_for(repo, now=now))
        except (board.StoreError, sqlite3.Error):
            pass
    try:
        adopted = adopt(schema.project_id, repo, present, limit=limit, now=now)
    except iface.TrackerRejected as err:
        return (), (), (f"{repo}: {err}",), ()
    except iface.TrackerError as err:
        return (), (), (), (f"{repo}: {err}",)
    if store is not None and not uncapped:
        try:
            for name in adopted.added:
                target_repo, _, raw = name.rpartition("#")
                if target_repo and raw.isdigit():
                    store.clear_add_skip(target_repo, int(raw))
            for line in adopted.refused:
                target = refused_add_target(line)
                if target is not None:
                    store.note_add_skip(
                        target[0],
                        target[1],
                        now=now,
                        cooldown_s=BOARD_ADD_COOLDOWN_S,
                        error=line,
                    )
        except (board.StoreError, sqlite3.Error):
            pass
    outage: list[str] = []
    if adopted.stopped is not None:
        message, retry_after = adopted.stopped
        outage.append(
            f"{repo}: board add rate limited, retry after {retry_after:g}s"
            f" ({message}); the rest carries to the next pass"
        )
    return tuple(adopted.added), tuple(adopted.refused), (), tuple(outage)


def _status_setup(reader, schema, *, uncapped=False):
    """``(limit, write, ids, field)`` when the Status step may write, else None.

    One predicate for the step's activation: a capped reader carrying
    the Status option ids, and a schema with the Status column. Both
    the step and the pulls resolution read this, so an unmapped
    project never pays for a pulls listing it cannot use. The sweep
    runs uncapped: the cap reads as unlimited, while a missing writer,
    missing ids or missing column still read as unmapped.
    """
    limit = None if uncapped else getattr(reader, "board_status_limit", None)
    write = getattr(reader, "write_option", None)
    ids = getattr(reader, "board_status_ids", None)
    if limit is None and not uncapped:
        return None
    if write is None or not ids:
        return None
    if limit is not None and limit <= 0:
        return None
    field = schema.fields.get("board_status")
    if field is None:
        return None
    return limit, write, ids, field


def _pulls_budget(pulls_max_calls):
    """The pulls listing cap: explicit wins, else the host setting.

    An unreadable host setting falls back to the mirrored default, the
    way the drive gate falls back to its own: the gate reports the
    settings problem in the same pass, so the step stays quiet.
    """
    if pulls_max_calls is not None:
        return pulls_max_calls
    try:
        return settings.load(root=None)["drive.pulls_max_calls"]
    except settings.SettingsError:
        return DEFAULT_PULLS_MAX_CALLS


def _resolve_status_pulls(reader, repo, *, max_calls, merged_since=None):
    """``(open numbers, merged pulls, "")`` for the Status step, one listing.

    Resolves the repo's linked pull requests once through the tracker's
    ``pulls_index`` seam and files the open ones by linked ticket, so
    the step spends at most ``max_calls`` listing calls per repo per
    pass instead of one read per card. With ``merged_since`` None the
    listing reads open pulls only and costs no closed-pull call, the
    way the step always read; with a bound it also pages the merged
    pull requests updated since the bound, scoped the way the dispatch
    gate scopes them. A closed-without-merge pull is filed nowhere:
    its ticket still needs its round. A non-positive budget lists
    nothing and reads as capped. Returns ``(None, None, cause)`` when
    the listing is unreadable or the budget stopped it early: open
    cards then keep their Status (closed cards still derive Done, which
    needs no pulls). A rate-limit answer raises ``TrackerRateLimited``;
    any other failure raises ``TrackerError``; the caller turns both
    into lines, never a crash.
    """
    if max_calls <= 0:
        return None, None, f"pulls lookup limited at {max_calls} call(s)"
    try:
        index = reader.pulls_index(repo, max_calls, merged_since=merged_since)
    except iface.TrackerRateLimited:
        raise
    except Exception as err:
        raise iface.TrackerError(str(err) or type(err).__name__) from err
    if not index.complete:
        return None, None, f"pulls lookup limited at {max_calls} call(s)"
    open_numbers = set()
    merged_by_issue: dict = {}
    for number, linked in index.by_issue.items():
        for pull in linked:
            if getattr(pull, "kind", "pr") != "pr":
                continue
            state = getattr(pull, "state", "")
            if state == "open":
                open_numbers.add(number)
            elif state == "merged":
                merged_by_issue.setdefault(number, []).append(pull)
    return open_numbers, merged_by_issue, ""


def _claim_starts(store, cards):
    """``{(repo, number): claim start}`` for the open issue cards. Pure read.

    The one place the Status path resolves claim starts for the merged
    scope: the stored claim behind each open card, whatever its
    liveness. A card with no stored claim reads as unclaimed, so any
    merged pull counts, the way the dispatch gate withdraws unclaimed
    tickets on any merged link.
    """
    starts = {}
    for card in cards or ():
        if getattr(card, "kind", "issue") != "issue":
            continue
        if card.state == "closed":
            continue
        claim = store.claim_of(card.repo, card.number)
        if claim is not None:
            starts[(card.repo, card.number)] = claim.claimed_at
    return starts


def _in_scope_merged(merged_by_issue, claims_by_key, repo):
    """The issue numbers with an in-scope merged pull. Pure.

    The one place the Status path scopes merges against claim starts,
    mirroring the dispatch gate's merged scope: a pull merged since
    the ticket's current claim start means the work landed during this
    round, so the card reads Done; a ticket with no claim reads the
    same way. A pull merged before the claim start reads as
    landed-before-this-round (a reopened ticket picked up again), so
    it never promotes. A merge at exactly the claim start, or with no
    readable time, promotes, failing closed without an ordering proof,
    the way the gate withdraws. ``claims_by_key`` maps
    ``(repo, number)`` to the claim start, or None when the caller has
    none (every row reads as unclaimed).
    """
    in_scope = set()
    for number, linked in (merged_by_issue or {}).items():
        claimed_at = None
        if claims_by_key is not None:
            claimed_at = claims_by_key.get((repo, number))
        for pull in linked:
            if getattr(pull, "state", "") != "merged":
                continue
            if claimed_at is None:
                in_scope.add(number)
                break
            merged_at = getattr(pull, "merged_at", 0.0)
            if not isinstance(merged_at, (int, float)) or merged_at <= 0:
                merged_at = getattr(pull, "updated_at", 0.0)
            if not isinstance(merged_at, (int, float)) or merged_at >= claimed_at:
                in_scope.add(number)
                break
    return in_scope


class StatusPulls(NamedTuple):
    """The Status step's setup plus its resolved pulls, from `status_pulls`.

    ``setup`` is the step's activation triple (None when the project is
    unmapped), ``pulls`` the issue numbers holding an open linked pull
    (None when the listing is unknown), ``merged`` the issue numbers
    holding an in-scope merged linked pull (None together with
    ``pulls`` when the listing is unknown, else the scoped set, empty
    when nothing merged), ``pulls_error`` why it is unknown, and
    ``rate_limited`` the rate-limit error when the listing was
    limited: the caller halts or notes it, and both sets stay unknown
    either way.
    """

    setup: tuple | None
    pulls: set[int] | None
    merged: set[int] | None
    pulls_error: str
    rate_limited: iface.TrackerRateLimited | None


def status_pulls(
    reader, schema, repo, cards, *, pulls_max_calls, uncapped=False, claims_by_key=None, now=None
):
    """``StatusPulls`` for one repo: the setup gate plus one pulls listing.

    The one resolver the pass and the sweep plan share: the setup gate
    first, so an unmapped project resolves without contacting the
    tracker; then one ``pulls_index`` listing when an open ticket needs
    pulls, capped by ``pulls_max_calls`` (None reads the host setting).
    A closed-only poll lists nothing, the way the pass already skips
    it. With ``now`` the listing also pages the merged pull requests
    updated since the dispatch gate's bound (the older of the oldest
    claim start behind the tickets and the horizon behind ``now``),
    and the returned ``merged`` set holds the tickets whose merge is
    in scope against ``claims_by_key``; without ``now`` the listing
    stays open-only and ``merged`` reads as no merges, the way the
    step always read. A limited listing resolves to unknown pulls with
    the rate-limit error carried for the caller; any other listing
    failure resolves to unknown pulls with its line.
    """
    setup = _status_setup(reader, schema, uncapped=uncapped)
    if setup is None:
        return StatusPulls(None, set(), set(), "", None)
    if not any(
        getattr(card, "kind", "issue") == "issue" and card.state != "closed" for card in cards
    ):
        return StatusPulls(setup, set(), set(), "", None)
    merged_since = None
    if now is not None:
        numbers = [
            card.number
            for card in cards
            if getattr(card, "kind", "issue") == "issue" and card.state != "closed"
        ]
        merged_since = eligibility.merged_since_for(repo, numbers, claims_by_key, now=now)
    try:
        pulls, merged_by_issue, pulls_error = _resolve_status_pulls(
            reader, repo, max_calls=_pulls_budget(pulls_max_calls), merged_since=merged_since
        )
    except iface.TrackerRateLimited as err:
        return StatusPulls(setup, None, None, "", err)
    except iface.TrackerError as err:
        return StatusPulls(setup, None, None, str(err), None)
    return StatusPulls(
        setup, pulls, _in_scope_merged(merged_by_issue, claims_by_key, repo), pulls_error, None
    )


def _held_keys(cards, hold_label=hold.HOLD_LABEL):
    """The ``(repo, number)`` keys the maintainer holds. Pure reads.

    The one place the board Status path resolves held cards: a card
    whose reading carries the hold label never derives Claimed.
    ``hold_label`` None disables the read, so callers without a label
    keep today's behavior.
    """
    if hold_label is None:
        return set()
    held = set()
    for card in cards or ():
        if hold.labels_held(getattr(card, "labels", None) or (), hold_label):
            held.add((card.repo, card.number))
    return held


def sync_board_status(
    store,
    reader,
    schema,
    repo,
    cards,
    *,
    now,
    pulls=None,
    pulls_error="",
    merged=None,
    live=None,
    uncapped=False,
    hold_label=hold.HOLD_LABEL,
) -> StatusOutcome:
    """Set the Status column from the derived state, up to the pass cap.

    The derived state per card is closed means done, an in-scope
    merged linked pull means done, a live claim means claimed, an open
    linked pull request means in review, otherwise available; a held
    card is never Claimed, so it derives Done (merged pull), In review
    (open pull) or Available whatever its claim says.
    ``live`` holds the ``(repo, number)`` keys
    with a live agent, or None when liveness is unknown: only live
    claims derive Claimed, so a stale Claimed card falls back to Done
    (merged pull), In review (open pull) or Available, while unknown
    reads every claim as live. Only states the board config names an
    option id for are synced; a project mapping none of them, a reader
    without a status cap, or a schema without the Status column all
    read as unmapped and change nothing. Pull-request cards are skipped
    like everywhere else: only tickets carry a Status. A card a person
    moved (its live Status differs from the recorded last set) rests
    until the derived state changes, then writes again. Writes only
    land when the live Status differs from the derived one, one write
    per changed card, at most the reader's cap per pass; the rest
    carries to the next pass. The sweep runs uncapped: every drifted
    card is written in one run. A failed card is one status line and
    the step moves on, and a persistently refused card cools: while
    cooling the step skips it without attempting or counting it, like
    the adopt step.

    ``pulls`` is the per-issue set of issue numbers holding an open
    linked pull and ``merged`` the per-issue set holding an in-scope
    merged linked pull, both resolved once per repo by the caller
    through the tracker's ``pulls_index`` seam (closed-without-merge
    pulls never count); ``None`` for either means the listing was
    unreadable or capped, with the cause in ``pulls_error``. An open
    card with unknown pulls rests with one status line naming the
    cause, while a closed card still derives Done, which needs no
    pulls.
    """
    setup = _status_setup(reader, schema, uncapped=uncapped)
    if setup is None:
        return StatusOutcome((), (), ())
    limit, write, ids, field = setup
    by_name = boardstatus.option_names(field.options)
    held = _held_keys(cards, hold_label)
    claimed_keys = boardsweep.live_claims(
        {
            (card.repo, card.number)
            for card in cards
            if getattr(card, "kind", "issue") == "issue"
            and card.state != "closed"
            and store.claim_of(card.repo, card.number) is not None
        },
        live,
    )
    written: list[str] = []
    errors: list[str] = []
    status_errors: list[str] = []
    for card in cards:
        if getattr(card, "kind", "issue") != "issue":
            continue
        if card.state == "closed":
            has_open_pull = False
            has_merged_pull = False
        elif pulls is None or merged is None:
            status_errors.append(f"{card.repo}#{card.number}: {pulls_error}")
            continue
        else:
            has_open_pull = card.number in pulls
            has_merged_pull = card.number in merged
        claimed = (card.repo, card.number) in claimed_keys
        derived = boardstatus.derive(
            card.state,
            has_open_pull,
            claimed,
            held=(card.repo, card.number) in held,
            has_merged_pull=has_merged_pull,
        )
        extra = card.extra if isinstance(card.extra, dict) else {}
        current_name = extra.get("board_status") or ""
        if not isinstance(current_name, str):
            current_name = ""
        current = by_name.get(current_name) if current_name else ""
        record = store.status_set_of(card.repo, card.number)
        action, payload = boardstatus.decide(current, record, derived, ids)
        if action == "record":
            store.record_status_set(
                card.repo, card.number, payload.option_id, payload.derived, now=now
            )
        elif action == "write":
            if limit is not None and len(written) >= limit:
                continue
            if not uncapped and store.add_skip_cooling(card.repo, card.number, now=now):
                continue
            try:
                write(card.repo, card.number, payload)
            except iface.TrackerRateLimited as err:
                errors.append(
                    f"{repo}: board status rate limited, retry after {err.retry_after:g}s"
                    f" ({err}); the rest carries to the next pass"
                )
                return StatusOutcome(tuple(written), tuple(errors), tuple(status_errors))
            except iface.TrackerError as err:
                status_errors.append(f"{card.repo}#{card.number}: {err}")
                if not uncapped and _coolable_status_error(str(err)):
                    store.note_add_skip(
                        card.repo,
                        card.number,
                        now=now,
                        cooldown_s=BOARD_ADD_COOLDOWN_S,
                        error=str(err),
                    )
                continue
            store.clear_add_skip(card.repo, card.number)
            store.record_status_set(card.repo, card.number, payload, derived, now=now)
            written.append(f"{card.repo}#{card.number}")
    return StatusOutcome(tuple(written), tuple(errors), tuple(status_errors))


#: Markers of a Status write failure that repeats until the board is
#: fixed by hand: the one allowlist the write cool-down reads. Anything
#: else (an unreachable tracker, a rate limit, a malformed answer, a
#: timeout) retries next pass, so one transient failure never silences
#: a card's retries for an hour.
_PERSISTENT_STATUS_MARKERS = (
    UNKNOWN_BOARD_ITEM.lower(),
    "is missing",
    "bad board",
    "is not on field",
    "not found within",
    "board rejected",
    "board value for ",
    "board item is not an object",
    "board field values are not a list",
)


def _coolable_status_error(text) -> bool:
    """Whether a Status write failure is set aside instead of retried next pass. Pure.

    The one classifier for persistent write refusals: only a failure
    naming a marker above cools (an unknown item, a missing field, a
    bad value, a stale option, an item past the scan cap, a refused
    mutation, or a value of the wrong field kind reads the same answer
    every pass until the board changes by hand). An unreachable tracker or a
    rate limit is transient (the outage path already paces it), and so
    is anything unrecognized: a malformed answer or a timeout retries
    next pass instead of cooling for an hour.
    """
    lowered = str(text).lower()
    return any(marker in lowered for marker in _PERSISTENT_STATUS_MARKERS)


def _sync_board_status(
    store,
    reader,
    schema,
    repo,
    cards,
    *,
    now,
    pulls_max_calls,
    live=None,
    uncapped=False,
    hold_label=hold.HOLD_LABEL,
):
    """The Status step with its pulls resolved once for the repo.

    Resolves through `status_pulls`, the accessor the sweep plan
    shares: an unmapped project or a closed-only poll lists nothing,
    so neither contacts the tracker. A rate-limited listing halts the
    step with the outage line; an unreadable or capped one rests the
    open cards with the cause while closed cards still derive Done.
    Returns the outcome with the resolved pulls and merges, so the
    drift recording reads the same listing instead of resolving it
    twice; a halted listing resolves to unknown, and the recording
    rests the open cards too.
    """
    claims_by_key = _claim_starts(store, cards)
    resolved = status_pulls(
        reader,
        schema,
        repo,
        cards,
        pulls_max_calls=pulls_max_calls,
        uncapped=uncapped,
        claims_by_key=claims_by_key,
        now=now,
    )
    limited = resolved.rate_limited
    if limited is not None:
        return (
            StatusOutcome(
                (),
                (
                    f"{repo}: board status rate limited, retry after {limited.retry_after:g}s"
                    f" ({limited}); the rest carries to the next pass",
                ),
                (),
            ),
            None,
            None,
            "",
        )
    return (
        sync_board_status(
            store,
            reader,
            schema,
            repo,
            cards,
            now=now,
            pulls=resolved.pulls,
            pulls_error=resolved.pulls_error,
            merged=resolved.merged,
            live=live,
            uncapped=uncapped,
            hold_label=hold_label,
        ),
        resolved.pulls,
        resolved.merged,
        resolved.pulls_error,
    )


def _record_board_drift(
    store,
    reader,
    schema,
    repo,
    found,
    *,
    pulls,
    pulls_error,
    merged=None,
    now,
    complete,
    live=None,
    adopted=(),
    hold_label=hold.HOLD_LABEL,
):
    """Reconcile this poll's drift verdicts in the store.

    The one recording path: the status and missing verdicts come from
    the same ``boardsweep`` finders the sweep runs, over the same poll
    cards, pulls and store state, so the pass, the sweep, the doctor
    and the dashboard never disagree on what drifted. What counts is
    the mapping, not the caps: the sweep fixes everything mapped
    without the per-pass caps, so mapped drift is always fixable in
    one command, while an unmapped project (no Status column, no
    option ids, no writer) has no fix path and records nothing. The
    per-pass caps only pace the pass; the verdicts stay objective. A
    corrupt stored row raises ``board.StoreError``: the caller reports
    it as one store line and records nothing, the way it already
    reports rows the upsert cannot apply. ``adopted`` names the
    ``repo#N`` refs this poll just added: they are already on the
    board, so the missing set clears them instead of counting them.
    """
    mapped = _status_setup(reader, schema, uncapped=True)
    status_active = mapped is not None
    names = boardstatus.option_names(mapped[3].options) if mapped is not None else {}
    ids = dict(mapped[2]) if mapped is not None else {}
    present = {(item.repo, item.number) for item in found}
    open_cards = boardsweep.store_cards(store.items(repo=repo, state="open"))
    boardsweep.reconcile(
        store,
        repo,
        cards=boardsweep.poll_cards(found),
        open_cards=open_cards,
        present=present,
        names=names,
        ids=ids,
        pulls=pulls,
        pulls_error=pulls_error,
        merged=merged,
        now=now,
        complete=complete,
        status_active=status_active,
        adopt_active=True,
        live=live,
        held=_held_keys(found, hold_label),
    )
    if complete:
        landed = set()
        for name in adopted:
            target_repo, hash_mark, raw = name.rpartition("#")
            if hash_mark == "#" and raw.isdigit():
                landed.add((target_repo, int(raw)))
        _record_board_missing(store, repo, open_cards, present, now=now, landed=landed)


def _record_board_missing(store, repo, open_cards, present, *, now, landed=frozenset()):
    """Maintain the off-board set over one complete poll. Pure bookkeeping.

    The one writer of the missing table: every open stored row the
    poll did not hold counts one more stalled pass, while a row back
    on the board, closed or gone clears. A partial poll proves
    nothing missing, so only a complete one reaches here. ``landed``
    holds the ``(repo, number)`` keys this poll just added: they are
    already on the board, so they clear instead of counting.
    """
    missing = {
        (move.repo, move.number)
        for move in boardsweep.missing_moves(open_cards, present=present, now=now)
    }
    for key in missing:
        if key[0] == repo and key not in landed:
            store.note_missing(key[0], key[1], now=now)
    for _, number, _, _ in store.missing_for(repo):
        if (repo, number) not in missing or (repo, number) in landed:
            store.clear_missing(repo, number)


def _stored_rows(store: board.Store):
    """``{(repo, number): stored row}`` for the board poll's snapshot, or None.

    One bulk store read per pass across every repository the board
    holds: the poll reuses a row's issue facts when they already cover
    the board node's own issue time, so an unchanged card costs no
    per-item REST call whatever repository it lives in, and pull-request
    cards hit their stored rows too. A store that cannot be listed reads
    as no snapshot at all: the poll falls back to live reads, and the
    per-item upserts report the corruption exactly as they do today.
    That covers both a corrupt row (``StoreError``) and a failing read
    below it (``sqlite3.Error``): the snapshot is a best-effort
    optimization, so any store-level read failure means live reads.
    """
    try:
        rows = store.poll_snapshot()
    except (board.StoreError, sqlite3.Error):
        return None
    return {(row.repo, row.number): row for row in rows}


def _seed_forks(store: board.Store, tracker, repo: str | None = None) -> None:
    """Prime the tracker's fork cache from the stored non-fork rows.

    Only a stored non-fork flag seeds the cache: a failed lookup
    once stored a guessed fork flag, so a stored fork flag may
    predate any verified read and is re-read live when the item is
    delivered, with the successful read overriding the stored value
    through the upsert. A stored non-fork flag always came from a
    successful read, so a known same-repo pull request still costs
    no ``pulls/{n}`` read even on a cold tracker. With ``repo`` only
    that repository's rows seed the cache (the feed's own repo);
    with None every repository's rows seed it (the board poll walks
    cross-repository cards, and the reader's fork cache is shared).
    A reader without the seam keeps today's behavior, and an
    unreadable store seeds nothing: the read then goes live and the
    upserts report the corruption exactly as they do today.
    """
    seed = getattr(tracker, "seed_forks", None)
    if seed is None:
        return
    try:
        rows = store.poll_snapshot()
    except (board.StoreError, sqlite3.Error):
        return
    seed(
        {
            (row.repo, row.number): False
            for row in rows
            if (repo is None or row.repo == repo)
            and getattr(row, "kind", "issue") == "pr"
            and not row.from_fork
        }
    )


def sync_board_repo(
    store: board.Store,
    reader,
    schema,
    repo: str,
    *,
    operators,
    now: float,
    max_pages: int,
    pulls_max_calls=None,
    live=None,
    uncapped=False,
    hold_label=hold.HOLD_LABEL,
) -> SyncResult:
    """Apply one board poll for ``repo``: page the board items oldest first
    (at most ``max_pages`` pages per call), upsert every returned reading,
    and advance the board cursor to the newest item applied.

    The reader's fork cache is primed from every stored pull-request
    row first, whatever repository it lives in: a stale pull-request
    card re-read live costs the issue read but no ``pulls/{n}`` read.

    The board cursor is its own clock: it is stored under
    ``BOARD_CURSOR_NAME``, never compared with the feed cursor, and never
    moves backwards. A poll stopped by ``max_pages`` stores its resume
    token under ``BOARD_PAGE_NAME`` and the next pass resumes from it; a
    poll that completes clears the token. A failed poll keeps the old
    cursor and the old token and reports the error; an empty poll changes
    nothing. A refused poll verifies nothing: the result carries
    ``read_refused`` so the caller treats the kept rows as unverified.
    An item whose upsert fails (a corrupt stored row, an
    unusable reading) is reported as one store error line naming the
    item and the pass moves on; the page token and cursor still advance
    past the consumed poll, and only applied items count as seen.
    Field-level compare falls out of the upsert: each reading merges
    per concept, so a reading that carries no board concepts keeps the
    stored ones, and only the cleared encoding (``None`` or an empty
    list, whatever the stored type) removes one. A board-only edit
    still moves the row forward, because a board-sourced reading
    carries the maximum of the issue and board times.

    A complete poll (started at the head, reached the end) also adopts
    the tracker repo's missing open and recently closed issues onto the
    board through the reader, up to its adopt cap; a truncated poll
    skips the adopt, since partial membership cannot prove anything
    missing. Failed adds are reported without failing the sync.

    Every poll, complete or resumed, also syncs the Status column from
    the derived state through the reader, up to its status cap: each
    card's decision is independent, so a partial view still sets the
    cards it holds. Failed writes are reported without failing the
    sync. The derived state is closed means Done, an in-scope merged
    linked pull means Done, a live claim means Claimed, an open linked
    pull means In review, otherwise Available: ``live`` holds the
    ``(repo, number)`` keys with a live agent (None reads every claim
    as live), so a stale Claimed card falls back to Done (merged pull),
    In review (open pull) or Available, and a held card is never
    Claimed. Linked pulls resolve once
    per repo through the reader's ``pulls_index`` seam, capped by
    ``pulls_max_calls`` (None reads the ``drive.pulls_max_calls`` host
    setting): the open ones derive In review and the in-scope merged
    ones derive Done, scoped against the stored claim starts the way
    the dispatch gate scopes them, while an unreadable or capped
    listing rests the open cards with the cause and closed cards still
    derive Done, and a rate-limited one halts the step with an outage
    line. The sweep runs uncapped: both caps read as unlimited and
    every drifted card is fixed in one run.

    Every poll also reconciles the board-drift verdicts in the store
    (``adopted`` and ``status_written`` name what this call fixed):
    the doctor and the dashboard read those flags, and the sweep lists
    them. A corrupt stored row the verdict read cannot parse is one
    store line, and records nothing.
    """
    old = store.get_cursor(repo, BOARD_CURSOR_NAME)
    page_after = store.get_cursor(repo, BOARD_PAGE_NAME)
    _seed_forks(store, reader)
    try:
        before = iface.parse_cursor(old) if old is not None else None
        found, resume = reader.poll(
            schema, after=page_after, max_pages=max_pages, stored=_stored_rows(store)
        )
    except iface.TrackerRejected as err:
        return SyncResult(0, old, (), refused=(f"{repo}: {err}",), read_refused=True)
    except iface.TrackerError as err:
        return SyncResult(0, old, (f"{repo}: {err}",))
    seen = 0
    store_errors: list[str] = []
    for item in found:
        try:
            store.upsert_item(_reading(item), operators=operators, now=now)
        except board.StoreError as err:
            store_errors.append(str(err))
            continue
        seen += 1
    adopt_added, adopt_lines, adopt_refused, adopt_outage = _adopt_after_poll(
        reader,
        schema,
        repo,
        found,
        page_after=page_after,
        resume=resume,
        now=now,
        uncapped=uncapped,
        store=store,
    )
    status, pulls, merged, pulls_error = _sync_board_status(
        store,
        reader,
        schema,
        repo,
        found,
        now=now,
        pulls_max_calls=pulls_max_calls,
        live=live,
        uncapped=uncapped,
        hold_label=hold_label,
    )
    if not store_errors:
        try:
            _record_board_drift(
                store,
                reader,
                schema,
                repo,
                found,
                pulls=pulls,
                pulls_error=pulls_error,
                merged=merged,
                now=now,
                complete=resume is None and page_after is None,
                live=live,
                adopted=adopt_added,
                hold_label=hold_label,
            )
        except board.StoreError as err:
            # The upserts above read clean, so this is new information
            # (a claims, status-set or drift row the verdict read could
            # not parse), worth its own line. When the upserts already
            # failed, the verdict read hits the same corruption, so it
            # is skipped instead of reporting the same row twice.
            store_errors.append(str(err))
    if resume is None:
        store.clear_cursor(repo, BOARD_PAGE_NAME)
    else:
        store.set_cursor(repo, BOARD_PAGE_NAME, resume)
    if not found:
        return SyncResult(
            0,
            old,
            tuple(adopt_outage) + tuple(status.errors),
            store_errors=tuple(store_errors),
            refused=tuple(adopt_refused),
            adopt_errors=tuple(adopt_lines),
            status_errors=tuple(status.status_errors),
            adopted=tuple(adopt_added),
            status_written=tuple(status.written),
        )
    cursor = iface.format_cursor(max(item.updated_at for item in found))
    if before is not None and before > iface.parse_cursor(cursor):
        cursor = old
    _store_cursor(store, repo, cursor, name=BOARD_CURSOR_NAME)
    return SyncResult(
        seen,
        cursor,
        tuple(adopt_outage) + tuple(status.errors),
        store_errors=tuple(store_errors),
        refused=tuple(adopt_refused),
        adopt_errors=tuple(adopt_lines),
        status_errors=tuple(status.status_errors),
        adopted=tuple(adopt_added),
        status_written=tuple(status.written),
    )


def resync_repo(
    store: board.Store,
    tracker: iface.Tracker,
    repo: str,
    *,
    operators,
    now: float,
) -> SyncResult:
    """Upsert the tracker's full listing for ``repo``, then mark stored
    rows the listing no longer holds as dirty. Deleted or transferred
    rows stay: only the tracker knows which they are.

    A listing that fails halfway keeps what was applied and marks
    nothing absent: an incomplete listing proves nothing missing. An
    item whose upsert fails (a corrupt stored row, an unusable reading)
    is reported as one store error line naming the item and the walk
    moves on; like a halfway failure, nothing is then marked absent,
    and only applied items count as seen.

    This is the only path that rebuilds claims: when the tracker shows
    an agent and the store holds no claim and no queued or sent agent
    write for the item, the claim is adopted with a recovery epoch. A
    shown agent inside the reserved loop namespaces is never adopted:
    the row stays unclaimed and is reported, so a foreign label can
    never read as a managed holder. A stored claim naming a different
    agent with nothing queued is a conflict between hosts: the store
    wins, and the item is reported in ``conflicts`` instead.
    Incremental sync and audit never adopt.
    """
    seen = 0
    listed: set[int] = set()
    stamps: list[float] = []
    errors: list[str] = []
    refused: list[str] = []
    store_errors: list[str] = []
    conflicts: list[str] = []
    shown: list[tuple[str, int, str]] = []  # tracker-reported claims, decided below
    _seed_forks(store, tracker, repo)
    try:
        walked: Iterator[iface.TrackerItem] = tracker.items(repo)
        for item in walked:
            try:
                store.upsert_item(_reading(item), operators=operators, now=now)
            except board.StoreError as err:
                store_errors.append(str(err))
                continue
            seen += 1
            listed.add(item.number)
            stamps.append(item.updated_at)
            if item.agent:
                shown.append((item.repo, item.number, item.agent))
    except iface.TrackerRejected as err:
        refused.append(f"{repo}: {err}")
    except iface.TrackerError as err:
        errors.append(f"{repo}: {err}")
    # Adoptions are decided after the walk: each upsert settles queued
    # writes (a fresher tracker value drops an overridden queue), so only
    # now does the outbox show which items korapy already spoke for. A
    # queued or sent agent write blocks adoption; a stored claim naming a
    # different agent is a conflict korapy wins instead. Adoptions enqueue
    # nothing, so one snapshot covers every item.
    spoken = {
        (row.repo, row.number)
        for row in store.outbox_rows()
        if row.field == "agent" and row.state in (board.QUEUED, board.SENT)
    }
    for shown_repo, shown_number, shown_agent in shown:
        if (shown_repo, shown_number) in spoken:
            continue
        if shown_agent.startswith(RESERVED_AGENT_PREFIXES):
            conflicts.append(
                f"{shown_repo}#{shown_number}: tracker shows reserved id"
                f" {shown_agent!r}, left unclaimed"
            )
            continue
        try:
            stored, _ = store.item(shown_repo, shown_number, now=now)
        except board.StoreError as err:
            # A row the walk applied but cannot be read back (its extra
            # is fine, so the upsert passed, yet another column is
            # corrupt): report it and move on. A row the walk already
            # failed on never reaches this loop, so lines stay unique.
            store_errors.append(str(err))
            continue
        holder = stored.agent if stored is not None else ""
        if not holder:
            store.adopt_claim(shown_repo, shown_number, shown_agent, epoch=int(now), now=now)
        elif holder != shown_agent:
            conflicts.append(f"{shown_repo}#{shown_number}: store={holder} tracker={shown_agent}")
    if not errors and not refused and not store_errors:
        absent = 0
        try:
            rows = store.items(repo=repo)
        except board.StoreError as err:
            # A corrupt row breaks the stored enumeration itself: like a
            # halfway listing failure, it proves nothing missing, so the
            # row is reported and nothing is marked absent.
            store_errors.append(str(err))
            rows = []
        for row in rows:
            if row.number not in listed:
                store.mark_absent(repo, row.number, now=now)
                absent += 1
        seen += absent
    if errors or refused or store_errors:
        # A cut-short listing proves nothing about the items past the
        # cut (a pacer refusal mid-walk, a halfway transport failure):
        # the cursor stays where it was, so the items after the cut
        # are read first next time instead of sitting below an
        # advanced cursor for good. Only a complete listing advances
        # it. This is the failure behind #809, applied to the pacer.
        cursor = store.get_cursor(repo, CURSOR_NAME)
    else:
        cursor = iface.format_cursor(max(stamps)) if stamps else store.get_cursor(repo, CURSOR_NAME)
    _store_cursor(store, repo, cursor)
    return SyncResult(
        seen, cursor, tuple(errors), tuple(conflicts), tuple(store_errors), tuple(refused)
    )


def audit_repo(
    store: board.Store,
    tracker: iface.Tracker,
    repo: str,
    *,
    operators,
    now: float,
    limit: int,
) -> SyncResult:
    """Re-read the ``limit`` rows verified least recently, one by one.

    One failing item does not stop the others: each failure is reported
    and the audit moves on, whether the live re-read (a tracker line, a
    refused line when the tracker answered with a rejection) or
    the upsert failed (a store line: a corrupt stored row, an unusable
    reading), and only applied items count as seen. A corrupt row that
    breaks the stored enumeration itself is reported as one store line
    and the audit reads nothing, rather than aborting the pass. The
    cursor is untouched.
    """
    seen = 0
    errors: list[str] = []
    refused: list[str] = []
    store_errors: list[str] = []
    try:
        rows = store.items(repo=repo)[: max(limit, 0)]
    except board.StoreError as err:
        return SyncResult(seen, store.get_cursor(repo, CURSOR_NAME), (), store_errors=(str(err),))
    for row in rows:
        try:
            item = tracker.item(row.repo, row.number)
        except iface.TrackerRejected as err:
            refused.append(f"{row.repo}#{row.number}: {err}")
            continue
        except iface.TrackerError as err:
            errors.append(f"{row.repo}#{row.number}: {err}")
            continue
        try:
            store.upsert_item(_reading(item), operators=operators, now=now)
        except board.StoreError as err:
            store_errors.append(str(err))
            continue
        seen += 1
    return SyncResult(
        seen,
        store.get_cursor(repo, CURSOR_NAME),
        tuple(errors),
        store_errors=tuple(store_errors),
        refused=tuple(refused),
    )
