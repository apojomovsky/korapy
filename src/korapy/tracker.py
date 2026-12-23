"""The tracker interface: tickets, labels and claims, without a provider in it.

Only the adapters (today: GitHub through ``gh``) know provider URLs or
API shapes. Everything else takes a ``Tracker`` object. Nothing here
imports ``gh`` or knows a provider's URL layout.
"""

import datetime
from typing import Iterator, NamedTuple, Protocol


class TrackerError(Exception):
    """The tracker could not be reached or answered something unusable.

    A missing item is a ``TrackerError`` too, never ``None``: callers
    fail closed. Exit code 3 through the CLI: a remote or service
    unreachable.
    """

    exit_code = 3


class TrackerRateLimited(TrackerError):
    """The tracker answered with a rate limit: stop the pass, retry later.

    A subclass of ``TrackerError`` so callers that do not pace still fail
    closed with exit code 3. ``retry_after`` is the seconds the answer
    asked to wait before the next write; past the reset-wait give-up it
    stays the seconds until the reported reset, never the default.
    """

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


class TrackerRejected(TrackerError):
    """The tracker answered with a validation rejection: the write itself
    is refused, not the connection.

    A subclass of ``TrackerError`` so callers that do not distinguish it
    still fail closed. Its exit code is 1, not 3: the tracker answered,
    so nothing is unreachable. Callers that report (the mirror pass)
    keep the write queued with the real reason and say rejected, never
    unreachable.
    """

    exit_code = 1


class TrackerNotFound(TrackerError):
    """The tracker answered, but the item is not there: a proven miss.

    A subclass of ``TrackerError`` so callers that do not distinguish it
    still fail closed with exit code 3. Callers that do (the ticket lint)
    read it as missing, never as unreachable.
    """


#: Priority names, highest first. The shared vocabulary every adapter
#: derives the plain priority string from, and the order the dispatch
#: pass ranks by. A second adapter reuses this order; it never forks it.
PRIORITIES = ("urgent", "high", "normal", "low", "backlog")

#: The label prefix that carries an issue's rank. The adapter derives the
#: plain priority strings from it; the bootstrap set below derives the
#: priority label names from it. One fact, one place.
PRIORITY_PREFIX = "priority:"


def priority_rank(priority) -> int:
    """The board priority's rank, higher first. Pure.

    The one rank behind both the dispatch sort and the policy weights:
    it follows the shared highest-first order above; anything outside
    it (including no priority) ranks zero and sorts last.
    """
    if priority in PRIORITIES:
        return len(PRIORITIES) - PRIORITIES.index(priority)
    return 0


def priority_class(labels, priority="", extra=None) -> str:
    """The ticket's priority class from its labels and board rank. Pure.

    The one resolver for a ticket's class: the board rank in `extra`
    wins when present (the stored override), else the label-derived
    `priority` (the `priority:*` rank the adapter derives through the
    one order above), else the bare `low` label the review process
    files its lows under, else "". A `priority:*` label always beats
    the bare `low` label, so a ticket carrying both resolves to the
    prefixed rank. Anything unreadable (no labels, a non-string
    rank) reads empty, failing closed.
    """
    if isinstance(extra, dict):
        board_rank = extra.get("priority")
        if isinstance(board_rank, str) and board_rank:
            return board_rank
    if isinstance(priority, str) and priority:
        return priority
    for name in labels or ():
        if isinstance(name, str) and name == "low":
            return "low"
    return ""


class BootstrapLabel(NamedTuple):
    """One label `github setup` bootstraps: its name plus its description.

    Colors stay in the adapters (a provider detail); the description
    rides along so a fresh label reads the same everywhere.
    """

    name: str
    description: str


#: The people-owned labels korapy ever adds. The decision protocol
#: holds a ticket for the maintainer with `needs-decision`; the research
#: finish adds `researched` to an answered question. No adapter
#: exposes a general label write, so any other name is refused.
NEEDS_DECISION = "needs-decision"

#: A ticket carrying this label waits for triage to a repository: no
#: agent takes it until the maintainer routes it.
NEEDS_TRIAGE = "needs-triage"

#: A ticket carrying this label must run on real hardware: no agent
#: takes it. The ready-made policy holds it with the other
#: people-owned labels; korapy never adds or removes it, so the label
#: joins no bootstrap set and no adapter write.
NEEDS_HARDWARE = "needs-hardware"

#: A ticket carrying this label is held for the maintainer: no agent takes
#: it and no resume revives it. The one fact behind the hold
#: predicate (`hold`), the setting default (`board.hold_label`) and
#: the label bootstrap below: every reader goes through this name,
#: never a second literal. A configured `board.hold_label` names a
#: different label; the default is this one.
HOLD_LABEL = "hold"

#: A ticket carrying this label is a research question, not a change:
#: it starts with the research worker prompt and finishes as a
#: Findings comment, never a pull request.
RESEARCH = "research"

#: The loop adds this label to a research ticket whose Findings
#: comment exists. A ticket carrying it is done; the finding stays
#: visible as an attention item until acknowledged.
RESEARCHED = "researched"

#: The fixed board label set `github setup` bootstraps: exactly the
#: labels the rest of korapy reads, no more. `ready` is the dispatch
#: label `korapy init` writes for new projects (`board.ready`);
#: `needs-triage` and `needs-decision` are
#: the triage and decision flow; `hold` blocks `resume`;
#: `research` marks a research question and `researched` marks one
#: answered; the `priority:*` names follow `PRIORITIES` in rank order.
BOOTSTRAP_LABELS = (
    BootstrapLabel("ready", "marks an issue an agent may take"),
    BootstrapLabel(NEEDS_TRIAGE, "waiting for triage to a repository"),
    BootstrapLabel(NEEDS_DECISION, "waiting on the maintainer's decision"),
    BootstrapLabel(HOLD_LABEL, "held for the maintainer; resume refuses while present"),
    BootstrapLabel(RESEARCH, "a research question, answered by a Findings comment"),
    BootstrapLabel(RESEARCHED, "a research question with its Findings comment"),
    BootstrapLabel(f"{PRIORITY_PREFIX}urgent", "handled first"),
    BootstrapLabel(f"{PRIORITY_PREFIX}high", "a correctness bug, a broken gate, or a flaky test"),
    BootstrapLabel(f"{PRIORITY_PREFIX}normal", "a feature"),
    BootstrapLabel(f"{PRIORITY_PREFIX}low", "cleanup or docs"),
    BootstrapLabel(f"{PRIORITY_PREFIX}backlog", "someday, when nothing else waits"),
)


def bootstrap_labels(hold_label: str | None = None) -> tuple[BootstrapLabel, ...]:
    """The effective bootstrap set for a project. Pure.

    The one resolver for which labels setup bootstraps: `hold_label`
    carries the project's resolved `board.hold_label` and substitutes
    the hold entry's name, keeping its description, so setup, the gate
    and the policy agree on one label. None or empty reads as the
    default, failing closed: the hold never opts out through this
    parameter. A custom label that names another bootstrap label is a
    `ValueError`: setup would otherwise create two labels with one
    name, and the gate could no longer tell them apart.
    """
    if not hold_label or hold_label == HOLD_LABEL:
        return BOOTSTRAP_LABELS
    others = {label.name for label in BOOTSTRAP_LABELS if label.name != HOLD_LABEL}
    if hold_label in others:
        raise ValueError(f"board.hold_label {hold_label!r} collides with a bootstrap label")
    return tuple(
        BootstrapLabel(hold_label, label.description) if label.name == HOLD_LABEL else label
        for label in BOOTSTRAP_LABELS
    )


class LabelReport(NamedTuple):
    """The idempotent ensure outcome for one repository.

    `created` holds the labels the call made, `kept` the ones already
    present and left byte-identical, `refused` the ones the account may
    not create. A failed call raises `TrackerError` instead.
    """

    created: tuple[str, ...]
    kept: tuple[str, ...]
    refused: tuple[str, ...]


class UnknownOption(TrackerError):
    """A korapy-owned write names a concept the board config never mapped.

    A subclass of ``TrackerError`` so callers that do not handle it still
    fail closed with exit code 3. The mirror drops the write with reason
    ``unknown-option`` instead of retrying: korapy never invents a mapping.
    """


class TrackerItem(NamedTuple):
    repo: str  # "owner/name" as the tracker names it
    number: int
    kind: str  # "issue" | "pr"
    title: str
    body: str
    # "open" | "closed", plus "merged" for pull requests from a
    # pulls_index listing (feeds never report merged, only closed).
    state: str
    author: str
    labels: tuple[str, ...]
    priority: str  # derived from the priority:* label, else ""
    assignees: tuple[str, ...]
    url: str
    updated_at: float  # epoch seconds
    from_fork: bool
    agent: str = ""  # derived from the agent:* label, else ""
    status: str = ""  # derived from the status:* label, else ""
    extra: dict | None = None  # board concepts; normalized to {} on read
    # Epoch seconds of the merge for a merged pull, else 0.0: the scope
    # reads the merge time, not the last activity, so a comment after
    # the merge never re-arms the withdrawal.
    merged_at: float = 0.0
    # Epoch seconds of the ticket's creation, else 0.0: the timeline
    # reads the filed time from here, never from a sync stamp. A
    # missing or null creation stamp reads as unknown, never a guess.
    created_at: float = 0.0


class PullsIndex(NamedTuple):
    """One repo's open and recently merged pull requests, keyed by ticket.

    ``by_issue`` maps each linked ticket to its open pull requests plus
    its merged pull requests updated since ``merged_since``, oldest
    first; ``calls`` counts the listing calls the index cost;
    ``complete`` is False when the caller's budget stopped the listing
    early, leaving a partial index the caller must fail closed on.
    Pull requests closed without merging are filed nowhere.
    """

    by_issue: dict[int, list[TrackerItem]]
    calls: int
    complete: bool


class Tracker(Protocol):
    """Tickets and their change feed, provider-neutral."""

    def item(self, repo: str, number: int) -> TrackerItem:
        """One item, fetched fresh. Raises ``TrackerError`` when the
        tracker is unreachable, the answer is unusable, or the item is
        missing."""
        ...

    def changes(self, repo: str, cursor: str | None) -> tuple[list[TrackerItem], str]:
        """Items updated since ``cursor``, and the next cursor.

        ``None`` reads from the beginning of the feed window. The next
        cursor never moves backwards, and an item updated during the
        call is never skipped.
        """
        ...

    def items(self, repo: str) -> Iterator[TrackerItem]:
        """Every item, for a full resync."""
        ...

    def pulls_index(
        self, repo: str, max_calls: int, *, merged_since: float | None = None
    ) -> PullsIndex:
        """The open and recently merged pull requests on ``repo``, by ticket.

        One paged listing per state, not one read per ticket: a pull
        request links to a ticket when it references it the way the
        adapter reads as closing or relating it (on GitHub: a close
        keyword or `Refs` line naming the ticket in the title or body,
        outside fenced code). ``by_issue`` maps each linked ticket
        number to its open pull requests plus its merged pull requests
        updated since ``merged_since``, oldest first; ``calls`` counts
        the listing calls the index cost; ``complete`` is False when
        ``max_calls`` stopped the listing early, in which case the
        index is partial and callers fail closed. ``merged_since``
        None lists no closed pull requests; production callers always
        pass the ``merged_since_for`` bound instead, so a recently
        merged unclaimed pull still lists. A pull
        request closed without merging is filed nowhere. A failed call
        raises `TrackerError`; a rate-limit answer raises
        `TrackerRateLimited` with the seconds to wait.
        """
        ...

    def write(self, repo: str, number: int, field: str, value: str) -> None:
        """Set one korapy-owned field (``agent`` or ``status``) on an item.

        ``value == ""`` clears the field. Anything outside the korapy-owned
        fields is refused with ``ValueError``. A failed call raises
        ``TrackerError``; a rate-limit answer raises ``TrackerRateLimited``
        with the seconds to wait, and a validation rejection raises
        ``TrackerRejected`` with the tracker's reason. A board-backed tracker raises
        ``UnknownOption`` for a concept the board config never mapped (the
        mirror drops it), and a plain ``TrackerError`` when the mapped
        field is absent from the live board (the rows stay queued).
        Writing the same value twice leaves one label behind: the write is
        idempotent.
        """
        ...

    def comment(self, repo: str, number: int, body: str) -> None:
        """Post one comment on an item, for the decision protocol only.

        The loop calls this with its own question when a ticket needs the
        maintainer; nothing else posts comments. A failed call raises
        ``TrackerError``; a rate-limit answer raises ``TrackerRateLimited``
        with the seconds to wait.
        """
        ...

    def comments(self, repo: str, number: int) -> tuple[str, ...]:
        """Bodies of the item's comments, oldest first. Read-only.

        The decision verb lists before posting, so a retry posts only
        when its decision line is absent; the loop also reads these
        for research tickets, to find the Findings comment that
        finishes them. A failed call raises ``TrackerError``; a
        rate-limit answer raises ``TrackerRateLimited`` with the
        seconds to wait.
        """
        ...

    def add_label(self, repo: str, number: int, label: str) -> None:
        """Add one loop-owned label to an item, for the protocols only.

        The loop calls this with the decision hold label or the
        research finish label; any other name is refused with
        ``ValueError``. A failed call raises ``TrackerError``; a
        rate-limit answer raises ``TrackerRateLimited`` with the seconds
        to wait.
        """
        ...

    def remove_label(self, repo: str, number: int, label: str, *, hold_label=None) -> None:
        """Remove one loop-owned label from an item, for the protocols only.

        The decision verb calls this with the single needs-decision label;
        the backfill calls it with the resolved hold label (``hold_label``,
        None reading as the default) to release a held ticket. Any other
        name is refused with ``ValueError``. Removing a label the
        item does not carry succeeds, so a retry converges instead of
        failing on its own earlier write. A failed call raises
        ``TrackerError``; a rate-limit answer raises ``TrackerRateLimited``
        with the seconds to wait.
        """
        ...

    def close(self, repo: str, number: int) -> None:
        """Close one open item, for the answer followup only.

        The loop calls this when a maintainer answer picks a closing
        option on a ticket that needs no code change, so the answered
        ticket stops holding its area within the same pass. Closing an
        already-closed item succeeds, so a retry converges. A failed
        call raises ``TrackerError``; a rate-limit answer raises
        ``TrackerRateLimited`` with the seconds to wait.
        """
        ...

    def ensure_labels(self, repo: str, *, hold_label: str | None = None) -> LabelReport:
        """Create the missing bootstrap labels on ``repo``, leave the rest alone.

        Idempotent: missing labels are created, existing labels are left
        byte-identical (never overwritten with an edited color or
        description), and labels the account may not create are reported
        as refused. `hold_label` carries the entry's resolved
        `board.hold_label` (None reads as the default): the hold entry
        is created under that name. A failed call raises ``TrackerError``;
        a rate-limit answer raises ``TrackerRateLimited`` with the
        seconds to wait.
        """
        ...

    def missing_labels(self, repo: str, *, hold_label: str | None = None) -> tuple[str, ...]:
        """Names of the bootstrap labels absent on ``repo``, in bootstrap order.

        Read-only: one label listing, never a create, so `doctor` can
        check the board labels without changing them. `hold_label`
        carries the entry's resolved `board.hold_label` (None reads as
        the default). A failed call raises ``TrackerError``; a
        rate-limit answer raises ``TrackerRateLimited`` with the seconds
        to wait.
        """
        ...

    def canonical_repo(self, repo: str) -> str:
        """The tracker's canonical `owner/name` for ``repo``.

        Read-only: a renamed repository answers its new name (the
        provider redirects the old one), so `doctor` can warn when the
        configured name drifts. A failed call raises ``TrackerError``;
        a rate-limit answer raises ``TrackerRateLimited``.
        """
        ...


#: Cursor wire shape: the UTC second an item was last updated. ISO by
#: the clock, lexicographic by accident; compare as epochs, never as text.
_CURSOR_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def parse_cursor(cursor: str) -> float:
    """Epoch seconds for an opaque cursor from ``changes``. A cursor from
    anywhere else is a ``TrackerError``, never a guess."""
    try:
        moment = datetime.datetime.strptime(cursor, _CURSOR_FORMAT)
    except (TypeError, ValueError):
        raise TrackerError(f"unusable tracker cursor {cursor!r}") from None
    return moment.replace(tzinfo=datetime.timezone.utc).timestamp()


def format_cursor(moment: float) -> str:
    """The opaque cursor for one ``updated_at`` epoch."""
    return datetime.datetime.fromtimestamp(moment, tz=datetime.timezone.utc).strftime(
        _CURSOR_FORMAT
    )


def render_ensure(repo: str, report: LabelReport) -> str:
    """The ensure report as ``setup`` and ``new`` output lines. Pure.

    One line per created label, one count for the labels left alone,
    and one fix line per refused label (the owner who can create it,
    or moving the board to the ops side).
    """
    lines = []
    for name in report.created:
        lines.append(f"created label {name} on {repo}\n")
    if report.kept:
        lines.append(f"kept {len(report.kept)} labels on {repo}\n")
    for name in report.refused:
        lines.append(
            f"refused label {name} on {repo}: ask an owner to create it,"
            " or move the board to the ops side\n"
        )
    return "".join(lines)


#: The board concept per ``BoardConfig`` attribute, in poll order. The
#: one mapping from a concept key to the config attribute holding its
#: board field name; the GitHub reader resolves live names through
#: this, and ``effective_spec`` resolves configured names through
#: this. A concept added here is never silently dropped anywhere.
BOARD_CONCEPT_ATTRS = (
    ("agent", "agent_field"),
    ("status", "status_field"),
    ("board_status", "status_column"),
    ("priority", "priority_column"),
    ("area", "area_column"),
    ("pool", "pool_column"),
    ("blocked_by", "blocked_by_column"),
)

#: The concepts korapy provisions, in standard order.
BOARD_CONCEPTS = tuple(concept for concept, _ in BOARD_CONCEPT_ATTRS)


class FieldSpec(NamedTuple):
    """One board field the provisioner ensures, as plain data.

    ``concept`` is the korapy concept key, ``name`` its board spelling,
    ``kind`` is ``"text"`` or ``"single_select"``, and ``options`` are
    the option names a created single-select field starts with (empty
    for text). ``keep_only`` marks a mapped Area or Pool: it must
    exist with the right kind and is then kept exactly as found, never
    created or topped up.
    """

    concept: str
    name: str
    kind: str
    options: tuple[str, ...]
    keep_only: bool = False


class BoardSpec(NamedTuple):
    """What the provisioner ensures, as plain data.

    The address is exactly one of ``number`` and ``project_id``, or
    neither in the bootstrap states where no table exists yet; ``title``
    is then the only way to find the board. ``repo`` is the
    ``"owner/name"`` to link, or ``""`` for no link. ``priority_map``
    is the config's existing option-id to rank map, copied, or ``None``
    when the config holds no map.
    """

    owner: str
    title: str
    repo: str
    fields: tuple[FieldSpec, ...]
    private: bool = True
    number: int | None = None
    project_id: str | None = None
    priority_map: dict[str, str] | None = None


class BoardProvision(NamedTuple):
    """The ensure outcome for one board: what ran and what refused.

    ``fields`` carries the live per-concept names after the final
    read-back, so the config writer never re-derives names from
    defaults. ``created`` names what the run made (``"project"``,
    ``"field:Agent"``, ``"option:Priority/High"``,
    ``"link:owner/name"``), ``kept`` what it left alone, ``refused``
    one fix line per refusal. ``priority_map`` is the live option id
    to rank map for the config file.
    """

    owner: str
    number: int | None
    project_id: str
    fields: tuple[FieldSpec, ...]
    created: tuple[str, ...]
    kept: tuple[str, ...]
    refused: tuple[str, ...]
    priority_map: dict[str, str]


class BoardPopulate(NamedTuple):
    """The adopt-issues outcome for one board: added, kept, refused.

    Adoption adds open issues only and writes no field value; each
    entry of ``refused`` is a fix line for one issue the run could not
    add.
    """

    added: tuple[str, ...]
    kept: tuple[str, ...]
    refused: tuple[str, ...]


class BoardAdopt(NamedTuple):
    """The adopt-missing outcome for one board pass: added, kept, refused.

    The pass adds open and recently closed issues missing from the
    board, up to its cap, through the one shared adder; each entry of
    ``refused`` is a fix line for one issue the pass could not add,
    retried on the next pass. ``stopped`` carries the rate limit that
    halted the run as ``(message, retry_after)``, or ``None`` when the
    run finished; the rest carries to the next pass.
    """

    added: tuple[str, ...]
    kept: tuple[str, ...]
    refused: tuple[str, ...]
    stopped: tuple[str, float] | None


def render_provision(repo: str, provision: BoardProvision) -> str:
    """One board ensure report as ``setup`` output lines. Pure.

    One line per created entry (``project``, ``field:Agent``,
    ``option:Priority/High``, ``link:owner/name``), one count for the
    entries left alone, and the provisioner's own fix line per refusal.
    """
    lines = []
    for name in provision.created:
        lines.append(f"created {name} on {repo}\n")
    if provision.kept:
        lines.append(f"kept {len(provision.kept)} board entries on {repo}\n")
    for line in provision.refused:
        lines.append(f"refused on {repo}: {line}\n")
    return "".join(lines)


def render_populate(repo: str, report: BoardPopulate) -> str:
    """One adopt-issues report as ``setup --populate`` output lines. Pure.

    Added entries name ``repo#number``; one line per added issue, one
    count for the issues already present, and the fix line per refusal.
    """
    lines = []
    for name in report.added:
        lines.append(f"added {name} to the board\n")
    if report.kept:
        lines.append(f"kept {len(report.kept)} board items on {repo}\n")
    for line in report.refused:
        lines.append(f"refused on {repo}: {line}\n")
    return "".join(lines)


class BoardProvisioner(Protocol):
    """One board's idempotent ensure and populate, provider-neutral."""

    def ensure_board(self, spec: BoardSpec) -> BoardProvision:
        """Create what the spec names and is missing, keep the rest.

        Never alters or deletes what exists. A spec that cannot run as
        given raises ``ValueError``; an unreachable provider raises
        ``TrackerError`` and a rate-limit answer raises
        ``TrackerRateLimited``.
        """
        ...

    def populate(self, project_id: str, repo: str) -> BoardPopulate:
        """Add the tracker repo's open issues missing from the board.

        Item-add only: no field value is ever written. Same errors as
        ``ensure_board``.
        """
        ...


#: The standard board as data: the seven concepts with their default
#: board spellings, kinds and creation options. The Priority options
#: are the five ranks title-cased, highest first; Status carries its
#: creation defaults; Area and Pool carry no options, so
#: ``effective_spec`` leaves them out until options are declared.
STANDARD_BOARD = (
    FieldSpec(concept="agent", name="Agent", kind="text", options=()),
    FieldSpec(concept="status", name="Agent state", kind="text", options=()),
    FieldSpec(
        concept="board_status",
        name="Status",
        kind="single_select",
        options=("Todo", "In Progress", "Done"),
    ),
    FieldSpec(
        concept="priority",
        name="Priority",
        kind="single_select",
        options=("Urgent", "High", "Normal", "Low", "Backlog"),
    ),
    FieldSpec(concept="area", name="Area", kind="single_select", options=()),
    FieldSpec(concept="pool", name="Pool", kind="single_select", options=()),
    FieldSpec(concept="blocked_by", name="Blocked by", kind="text", options=()),
)

#: The standard option name per rank, highest first. Derived from the
#: standard Priority field above, so the rank vocabulary stays in one
#: place.
_RANK_OPTION = dict(
    zip(PRIORITIES, next(f.options for f in STANDARD_BOARD if f.concept == "priority"))
)


def _spec_error(text: str) -> ValueError:
    """A spec refused before any lookup, naming the conflict."""
    return ValueError(text)


def _split_spec_repo(repo: object) -> tuple[str, str]:
    """``(owner, name)`` for a tracker repo, else ``ValueError``."""
    # `object` on purpose: misuse reads as `ValueError` (exit 4), never a
    # bare `AttributeError`, and the guard below stays a live check, not a dead one.
    if not isinstance(repo, str):
        raise _spec_error(f"bad board repo {repo!r}: want 'owner/name'")
    parts = repo.split("/")
    if len(parts) != 2 or not all(parts):
        raise _spec_error(f"bad board repo {repo!r}: want 'owner/name'")
    return parts[0], parts[1]


def _checked_options(flag: str, values) -> tuple[str, ...]:
    """Declared ``--area``/``--pool`` names deduplicated, else ``ValueError``.

    A bare string is refused outright: iterating it would silently split
    it into characters.
    """
    if isinstance(values, str):
        raise _spec_error(f"{flag} names must be a list or tuple of strings, got {values!r}")
    seen: tuple[str, ...] = ()
    for value in values or ():
        if not isinstance(value, str) or not value:
            raise _spec_error(f"{flag} names must be non-empty strings, got {value!r}")
        if value not in seen:
            seen += (value,)
    return seen


def effective_spec(
    *,
    variant,
    board,
    repo: str,
    title: str | None = None,
    owner: str | None = None,
    areas=(),
    pools=(),
) -> BoardSpec:
    """The provisioner spec for one repo entry: config names else standard.

    ``board`` is the entry's resolved ``BoardConfig`` (or ``None`` when
    no table exists yet), ``repo`` its tracker repo, and the remaining
    flags are the operator's ``--board-title``, ``--board-owner``,
    ``--area`` and ``--pool`` values. ``variant`` travels with the
    entry for the setup wiring; derivation never branches on it, the
    caller decides which entries are provisioned. A spec that cannot
    run (both addresses, a non-positive number, an empty flag value,
    a bad repo) raises ``ValueError`` before any lookup.
    """
    if not isinstance(variant, str) or not variant:
        raise _spec_error(f"bad tracker variant {variant!r}")
    repo_owner, repo_name = _split_spec_repo(repo)
    number = board.project_number if board is not None else None
    project_id = board.project_id if board is not None else None
    if number is not None and project_id is not None:
        raise _spec_error("board spec carries both a project number and a project id")
    if number is not None and (isinstance(number, bool) or number < 1):
        raise _spec_error(f"board spec project number must be positive, got {number!r}")
    if owner is None:
        eff_owner = board.project_owner if board is not None else repo_owner
    elif isinstance(owner, str) and owner:
        eff_owner = owner
    else:
        raise _spec_error(f"board owner flag must be a non-empty string, got {owner!r}")
    if title is None:
        eff_title = f"{repo_name} board"
    elif isinstance(title, str) and title:
        eff_title = title
    else:
        raise _spec_error(f"board title flag must be a non-empty string, got {title!r}")
    declared = {
        "area": _checked_options("--area", areas),
        "pool": _checked_options("--pool", pools),
    }
    standard = {field.concept: field for field in STANDARD_BOARD}
    fields = []
    for concept, attr in BOARD_CONCEPT_ATTRS:
        mapped = getattr(board, attr) if board is not None else ""
        if concept in declared:
            options = declared[concept]
            if options:
                fields.append(
                    FieldSpec(concept, mapped or standard[concept].name, "single_select", options)
                )
            elif mapped:
                fields.append(FieldSpec(concept, mapped, "single_select", (), keep_only=True))
        else:
            fields.append(
                FieldSpec(
                    concept,
                    mapped or standard[concept].name,
                    standard[concept].kind,
                    standard[concept].options,
                )
            )
    return BoardSpec(
        owner=eff_owner,
        title=eff_title,
        repo=repo,
        fields=tuple(fields),
        number=number,
        project_id=project_id,
        priority_map=dict(board.priority_map) if board is not None else {},
    )


class LiveOption(NamedTuple):
    """One live single-select option: stable id, display name and extras.

    The planner matches ranks by id first and name second, and resends
    ``color`` and ``description`` unchanged when it appends an option,
    so an append never resets people's option styling.
    """

    id: str
    name: str
    color: str = ""
    description: str = ""


class LiveField(NamedTuple):
    """One live board field as plain data: name, kind and options.

    The planner and the doctor share this shape: the planner matches
    spec names against it, and the doctor compares the raw list against
    the config, duplicates kept, so an ambiguity refuses instead of
    resolving to a pick.
    """

    name: str
    kind: str  # "text" | "single_select" | whatever the provider reports
    options: tuple[LiveOption, ...] = ()


class OwnerBoard(NamedTuple):
    """One board under an owner: its per-owner number and live title."""

    number: int
    title: str


class BoardSnapshot(NamedTuple):
    """One board's read-only shape for the doctor, as plain data.

    ``fields`` is the live raw field list the field comparison runs
    over; ``title`` is the configured board's live title and
    ``owner_boards`` every board under the same owner, for the
    duplicate-title warn. The fetch seam returns this beside nothing
    else: the comparison derives every row from it, so no caller
    re-reads the board to recover a name.
    """

    title: str
    fields: tuple[LiveField, ...]
    owner_boards: tuple[OwnerBoard, ...]


class FieldPlan(NamedTuple):
    """What the adapter must do about one spec field, in spec order.

    ``decision`` is ``"create"``, ``"keep"`` or ``"refuse"``. For a
    create, ``options`` are the option names to create with; for a kept
    Priority field missing ranks, ``options`` are the standard names to
    append while ``resend`` carries every existing option unchanged for
    the whole-list update (empty when nothing is appended). For a
    refusal, ``fix`` is the one fix line.
    """

    concept: str
    name: str
    kind: str
    decision: str  # "create" | "keep" | "refuse"
    options: tuple[str, ...] = ()
    resend: tuple[LiveOption, ...] = ()
    fix: str = ""


class BoardPlan(NamedTuple):
    """The ordered action list for one spec: per-field plans plus fallout.

    ``refused`` collects every ``FieldPlan.fix`` in spec order, and
    ``priority_map`` is the live option id to rank map for ranks the
    board already resolves; a rank with neither a live mapped id nor
    its standard name is omitted (its append is the fix).
    """

    fields: tuple[FieldPlan, ...]
    refused: tuple[str, ...]
    priority_map: dict[str, str]


def _refuse(concept: str, name: str, kind: str, fix: str) -> FieldPlan:
    """One refused field plan carrying its fix line."""
    return FieldPlan(concept=concept, name=name, kind=kind, decision="refuse", fix=fix)


def _plan_priority(
    spec_map: dict[str, str], live: LiveField
) -> tuple[tuple[str, ...], tuple[LiveOption, ...]]:
    """The Priority append and resend list for one kept field.

    Ranks resolve by mapped id first, then by standard name; only a
    rank with neither is appended under its standard name. Existing
    options ride the append unchanged, in live order.
    """
    live_by_name: dict[str, LiveOption] = {}
    for entry in live.options:
        live_by_name.setdefault(entry.name, entry)
    live_ids = {entry.id for entry in live.options}
    present = {
        rank for option_id, rank in spec_map.items() if option_id in live_ids and rank in PRIORITIES
    }
    missing = []
    for rank in PRIORITIES:
        if rank in present:
            continue
        if _RANK_OPTION[rank] in live_by_name:
            present.add(rank)
        else:
            missing.append(_RANK_OPTION[rank])
    if not missing:
        return (), ()
    return tuple(missing), live.options


def plan_board(spec: BoardSpec, live: tuple[LiveField, ...]) -> BoardPlan:
    """The adapter's action list for one spec over one live schema. Pure.

    Every spec field plans in spec order: an unambiguous live field
    with the right kind is kept (a kept Priority field appends ranks
    with neither a live mapped id nor their standard name), a missing
    field is created unless keep-only, and anything else refuses with
    a fix line. Unknown concepts, unknown kinds, and a creatable
    single-select with no options raise ``ValueError``: the spec
    cannot run as given.
    """
    for field in spec.fields:
        if field.concept not in BOARD_CONCEPTS:
            raise _spec_error(f"unknown board concept {field.concept!r}")
        if field.kind not in ("text", "single_select"):
            raise _spec_error(
                f"board field {field.name!r} for {field.concept} has an unknown kind {field.kind!r}"
            )
        if not field.keep_only and field.kind == "single_select" and not field.options:
            raise _spec_error(
                f"board field {field.name!r} for {field.concept} "
                "is single-select with no options to create"
            )
    spec_map = dict(spec.priority_map or {})
    by_name: dict[str, list[LiveField]] = {}
    for entry in live:
        by_name.setdefault(entry.name, []).append(entry)
    plans = []
    for field in spec.fields:
        matches = by_name.get(field.name, [])
        if len(matches) > 1:
            fix = (
                f"duplicate board field {field.name!r}: rename or delete "
                "the duplicate on the board, then re-run"
            )
            plans.append(_refuse(field.concept, field.name, field.kind, fix))
            continue
        if not matches:
            if field.keep_only:
                if field.concept in ("area", "pool"):
                    flag = f"--{field.concept}"
                    fix = (
                        f"board field {field.name!r} for {field.concept} "
                        f"is missing: re-run with {flag} NAME to create it"
                    )
                else:
                    fix = (
                        f"board field {field.name!r} for {field.concept} "
                        "is missing: add the field on the board by hand, then re-run"
                    )
                plans.append(_refuse(field.concept, field.name, field.kind, fix))
            else:
                plans.append(
                    FieldPlan(
                        concept=field.concept,
                        name=field.name,
                        kind=field.kind,
                        decision="create",
                        options=field.options,
                    )
                )
            continue
        found = matches[0]
        if found.kind != field.kind:
            fix = (
                f"board field {field.name!r} for {field.concept} has the wrong kind "
                f"(live {found.kind!r}, want {field.kind!r}): rename or delete "
                "the field on the board, then re-run"
            )
            plans.append(_refuse(field.concept, field.name, field.kind, fix))
            continue
        if field.keep_only:
            plans.append(
                FieldPlan(concept=field.concept, name=field.name, kind=field.kind, decision="keep")
            )
            continue
        if field.kind == "text" or field.concept != "priority":
            plans.append(
                FieldPlan(concept=field.concept, name=field.name, kind=field.kind, decision="keep")
            )
            continue
        seen: set[str] = set()
        duplicate = None
        for entry in found.options:
            if entry.name in seen:
                duplicate = entry.name
                break
            seen.add(entry.name)
        if duplicate is not None:
            fix = (
                f"duplicate board option {duplicate!r} on field {field.name!r}: "
                "rename or delete the duplicate on the board, then re-run"
            )
            plans.append(_refuse(field.concept, field.name, field.kind, fix))
            continue
        append, resend = _plan_priority(spec_map, found)
        plans.append(
            FieldPlan(
                concept=field.concept,
                name=field.name,
                kind=field.kind,
                decision="keep",
                options=append,
                resend=resend,
            )
        )
    ordered = tuple(plans)
    return BoardPlan(
        fields=ordered,
        refused=tuple(plan.fix for plan in ordered if plan.decision == "refuse"),
        priority_map=_final_priority_map(spec, ordered, live),
    )


def _final_priority_map(
    spec: BoardSpec, plans: tuple[FieldPlan, ...], live: tuple[LiveField, ...]
) -> dict[str, str]:
    """The live option id to rank map for the config file.

    The spec's existing id-to-rank entries whose ids are still live
    come first, then the live option carrying the standard name for
    each rank still unrepresented. A rank the board cannot resolve is
    omitted: its planned append is the fix.
    """
    plan = next((p for p in plans if p.concept == "priority"), None)
    if plan is None or plan.decision == "refuse":
        return {}
    field = next((f for f in live if f.name == plan.name), None)
    if field is None:
        live_ids: set[str] = set()
        live_by_name: dict[str, str] = {}
    else:
        live_ids = {entry.id for entry in field.options}
        live_by_name = {}
        for entry in field.options:
            live_by_name.setdefault(entry.name, entry.id)
    out: dict[str, str] = {}
    for option_id, rank in (spec.priority_map or {}).items():
        if option_id in live_ids and option_id not in out:
            out[option_id] = rank
    for rank in PRIORITIES:
        if rank in out.values():
            continue
        option_id = live_by_name.get(_RANK_OPTION[rank])
        if option_id is not None and option_id not in out:
            out[option_id] = rank
    return out
