"""One tracker factory for every repo: labels or board-backed, from settings.

``syncli``, ``mirrorcli``, ``drive`` and ``doctor`` all build repo
trackers through this module, so no other module decides the variant.
The factory reads the validated ``[repo.board]`` data off the resolved
settings and never re-reads the file. Production runs are wired here
too: paced REST for label mode, the raw ``gh`` runner for board mode
(the board reader paces its own GraphQL and per-item REST through the
shared bucket).
"""

import functools
from typing import NamedTuple

from korapy import boardstatus
from korapy import tracker as iface
from korapy.github import forge as github_forge
from korapy.github import gh
from korapy.github.board import (
    UNKNOWN_BOARD_ITEM,
    BoardReader,
    BoardSchema,
    BoardTracker,
    GithubBoardProvisioner,
)
from korapy.github.gh import paced_run_with_reset_wait
from korapy.github.tracker import GithubTracker

#: The forge adapter, reached through this module so the `korapy github`
#: verbs (which take plain `owner/name` spellings, not entries) never
#: import the adapter: they build the forge through `production_forge`
#: below and read the adapter's pure predicates (`is_repo_name` for the
#: usage check, `is_not_found` for the missing-PR signal) here.

#: The tracker variants one ``[[repo]]`` entry may name. ``settings``
#: imports this set instead of keeping its own copy.
VARIANTS = frozenset({"labels", "board"})

#: One board item's project items: the issue's board memberships, newest
#: first, filtered to the configured project by the reader. ``first: 20``
#: bounds one lookup; an issue is rarely on more boards than that, and a
#: longer list pages with ``after`` until ``hasNextPage`` ends it.
_ITEM = """query BoardItemByNumber($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      projectItems(first: 20, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          updatedAt
          project { id }
          fieldValues(first: 50) {
            nodes {
              __typename
              ... on ProjectV2ItemFieldTextValue {
                text field { ... on ProjectV2Field { id name } }
              }
              ... on ProjectV2ItemFieldSingleSelectValue {
                optionId name field { ... on ProjectV2SingleSelectField { id name } }
              }
            }
          }
        }
      }
    }
  }
}"""


def _fail(text) -> iface.TrackerError:
    return iface.TrackerError(f"unusable board answer: {text}")


def _split_repo(repo) -> tuple[str, str]:
    """``(owner, name)`` for a tracker repo, else ``TrackerError``."""
    parts = repo.split("/") if isinstance(repo, str) else []
    if len(parts) != 2 or not all(parts):
        raise iface.TrackerError(f"bad board repo {repo!r}")
    return parts[0], parts[1]


class BoardBackedTracker(BoardTracker):
    """A board repo's full tracker: board reads, board writes, REST feed.

    Reads and writes share the one injected ``run`` seam. One instance
    covers one pass: the board schema is fetched once and reused by every
    read (a targeted single-item read, the board step's poll), while the
    write scan keeps the parent's per-item cache. A later pass builds a
    new instance, so nothing goes stale across passes.
    """

    def __init__(
        self, board_config, run, pacer=None, *, max_pages, adopt_limit=None, status_limit=None
    ):
        super().__init__(board_config, run, pacer, max_pages=max_pages)
        self._project = None
        self._board_schema: BoardSchema | None = None
        self._adopt_limit = adopt_limit
        self._status_limit = status_limit

    @property
    def board_poll_pages(self) -> int:
        """The board page cap this instance polls and scans with."""
        return self._max_pages

    @property
    def board_adopt_limit(self) -> int | None:
        """The per-repo-per-pass adopt cap carried from settings, or None when unset."""
        return self._adopt_limit

    @property
    def board_status_limit(self) -> int | None:
        """The per-repo-per-pass Status write cap carried from settings.

        None when unset: the status step then stays read-only, the way
        the adopt step does without its cap.
        """
        return self._status_limit

    @property
    def board_status_ids(self) -> dict:
        """The derived key to Status option id map from the board config.

        Only states with a non-empty id are synced; the step reads an
        empty map as an unmapped project and changes nothing.
        """
        return boardstatus.status_ids(self._board)

    def _fetch_project_cached(self):
        """The live board project object, fetched once per instance.

        Reads and writes share this one fetch, so a pass that polls and
        then mirrors costs one schema call, not one per path.
        """
        if self._project is None:
            self._project = self._fetch_project()
        return self._project

    def _cached_schema(self):
        """``(project id, fields by name)``, over the shared fetch."""
        if self._schema is None:
            self._schema = self._project_index(self._fetch_project_cached())
        return self._schema

    def board_schema(self) -> BoardSchema:
        """The resolved board schema, over the shared fetch."""
        if self._board_schema is None:
            self._board_schema = self._parse_schema(self._fetch_project_cached())
        return self._board_schema

    def item(self, repo: str, number: int) -> iface.TrackerItem:
        """One item, board concepts overlaid on the live REST issue.

        A targeted GraphQL read finds the issue's board item no matter
        how large the board is (no page cap, no poll). Anything short of
        the full shape is a ``TrackerError``; an issue the board does not
        hold is one too, unless the REST issue behind it is closed:
        a closed issue never returns to the board, so it reads as the
        closed REST item instead of failing every pass as
        ``UNKNOWN_BOARD_ITEM``. An open issue missing from the board still
        raises: the adopt step owns that path.

        The schema comes from the per-instance memo, not from
        ``sync.cached_board_schema``: ``board.schema_max_age_s`` paces
        the board step only. The memo is enough because every caller
        builds its tracker inside one pass or one command, so the
        single-item reads fetch the schema live once per instance,
        however many items they read, and the write path shares that
        same fetch. The store cache would also hand this
        read a schema up to the setting's age, where a claim decision
        wants a live one.
        """
        schema = self.board_schema()
        try:
            node = self._fetch_single(schema.project_id, repo, number)
        except iface.TrackerError as err:
            if UNKNOWN_BOARD_ITEM not in str(err):
                raise
            rest_item, _ = self._issues.read_issue(repo, number)
            if rest_item.state != "closed":
                raise
            return rest_item
        rest_item, milestone = self._issues.read_issue(repo, number)
        by_field = {field.id: concept for concept, field in schema.fields.items()}
        board_time, texts, selects = self._node_item(by_field, node)
        extra = self._concepts(selects, texts, milestone, body=rest_item.body, repo=repo)
        return rest_item._replace(
            updated_at=max(board_time, rest_item.updated_at),
            agent=texts.get("agent", ""),
            status=texts.get("status", ""),
            extra=extra,
        )

    def changes(self, repo: str, cursor: str | None) -> tuple[list, str]:
        """The REST change feed, exactly as in label mode."""
        return self._issues.changes(repo, cursor)

    def items(self, repo: str):
        """Every REST item, oldest first, for a full resync."""
        return self._issues.items(repo)

    def pulls_index(self, repo: str, max_calls: int, *, merged_since: float | None = None):
        """The open and recently merged pull requests on the repo, by ticket.

        The board variant carries no pull requests of its own, but the
        pull requests still live on the repository, so the index
        delegates to the REST adapter like the change feed does.
        """
        return self._issues.pulls_index(repo, max_calls, merged_since=merged_since)

    def comment(self, repo: str, number: int, body: str) -> None:
        """One decision-protocol comment, through the REST adapter."""
        self._issues.comment(repo, number, body)

    def comments(self, repo: str, number: int) -> tuple[str, ...]:
        """Bodies of the item's comments, through the REST adapter.

        Comments live on the repository whatever the tracker variant,
        so a board repo reads through the same adapter call as a
        labels one.
        """
        return self._issues.comments(repo, number)

    def add_label(self, repo: str, number: int, label: str) -> None:
        """The loop-owned labels, through the REST adapter."""
        self._issues.add_label(repo, number, label)

    def remove_label(self, repo: str, number: int, label: str, *, hold_label=None) -> None:
        """One loop-owned label's removal, through the REST adapter.

        Labels live on the repository whatever the tracker variant, so
        a board repo removes through the same adapter call as a labels
        one. ``hold_label`` carries the resolved hold label for a
        backfill release, None reading as the default.
        """
        self._issues.remove_label(repo, number, label, hold_label=hold_label)

    def ensure_labels(self, repo: str, *, hold_label: str | None = None) -> iface.LabelReport:
        """The bootstrap labels, through the REST adapter.

        Labels live on the repository whatever the tracker variant, so
        a board repo bootstraps through the same adapter call. The
        resolved `board.hold_label` rides along to the adapter.
        """
        return self._issues.ensure_labels(repo, hold_label=hold_label)

    def missing_labels(self, repo: str, *, hold_label: str | None = None) -> tuple[str, ...]:
        """Names of the bootstrap labels absent on ``repo``, through the adapter."""
        return self._issues.missing_labels(repo, hold_label=hold_label)

    def canonical_repo(self, repo: str) -> str:
        """The tracker's canonical name, through the REST adapter.

        Labels and names live on the repository whatever the tracker
        variant, so a board repo answers through the same adapter call
        as a labels one.
        """
        return self._issues.canonical_repo(repo)

    def _fetch_single(self, project_id, repo, number):
        """The board item node behind ``repo#number``, else ``TrackerError``."""
        owner, name = _split_repo(repo)
        after = None
        while True:
            if after is None:
                payload = self._graphql(
                    _ITEM, owner=owner, name=name, number=number, caller="board"
                )
            else:
                payload = self._graphql(
                    _ITEM, owner=owner, name=name, number=number, after=after, caller="board"
                )
            nodes, info = self._single_page(payload, repo, number)
            for node in nodes:
                if self._node_project(node) == project_id:
                    if any(
                        self._node_project(other) == project_id
                        for other in nodes
                        if other is not node
                    ):
                        raise _fail(f"board item {repo}#{number} is ambiguous")
                    return node
            end, more = self._resume(info, len(nodes))
            if not more:
                raise iface.TrackerError(f"{UNKNOWN_BOARD_ITEM} {repo}#{number}")
            after = end

    def _single_page(self, payload, repo, number):
        """One project-items page as ``(nodes, pageInfo)``, else ``TrackerError``."""
        if not isinstance(payload, dict):
            raise _fail("board item is not an object")
        repository = payload.get("repository")
        if not isinstance(repository, dict):
            raise _fail("board repository is missing")
        issue = repository.get("issue")
        if issue is None:
            raise iface.TrackerError(f"{UNKNOWN_BOARD_ITEM} {repo}#{number}")
        if not isinstance(issue, dict):
            raise _fail("board issue is not an object")
        scoped = issue.get("projectItems")
        if not isinstance(scoped, dict):
            raise _fail("board project items are missing")
        nodes = scoped.get("nodes")
        if not isinstance(nodes, list):
            raise _fail("board project items are not a list")
        info = scoped.get("pageInfo")
        if info is None:
            return nodes, None
        if not isinstance(info, dict):
            raise _fail(f"bad board pageInfo {info!r}")
        more = info.get("hasNextPage")
        if not isinstance(more, bool):
            raise _fail(f"bad board pageInfo {info!r}")
        end = info.get("endCursor")
        if end is not None and not isinstance(end, str):
            raise _fail(f"bad board pageInfo {info!r}")
        return nodes, {"hasNextPage": more, "endCursor": end}

    def _node_project(self, node):
        """The board project id behind one item node, else ``TrackerError``."""
        if not isinstance(node, dict):
            raise _fail(f"board item is not an object: {node!r}")
        project = node.get("project")
        project_id = project.get("id") if isinstance(project, dict) else None
        if not isinstance(project_id, str) or not project_id:
            raise _fail(f"bad board item project {project!r}")
        return project_id

    def _node_item(self, by_field, node):
        """``(board_time, texts, selects)`` for one matched item node."""
        self._node_project(node)
        board_time = self._board_time(node)
        return (board_time, *self._node_values(by_field, node))


def is_board_tracker(tracker) -> bool:
    """Whether ``tracker`` runs the board step.

    A board tracker carries a cached schema, a board poll, and an
    integer page cap. The sync and dispatch passes branch on this, never
    on the variant: the factory decides the variant, the tracker's own
    shape decides the step.
    """
    pages = getattr(tracker, "board_poll_pages", None)
    return (
        callable(getattr(tracker, "board_schema", None))
        and callable(getattr(tracker, "poll", None))
        and isinstance(pages, int)
        and not isinstance(pages, bool)
    )


class RestBudgetSpent(iface.TrackerError):
    """One REST call the pass refused: its REST budget is spent.

    A ``TrackerError``, so every existing per-call handler stops its
    step and carries the rest to the next pass, exactly like any other
    outage. The message names the cap, never a rate limit, so it is
    never misread as a provider limit.
    """


class RestBudget:
    """One pass's own REST spend: counted, capped, carried to the next pass.

    ``max_calls`` is the pass's REST call budget (a positive integer;
    anything else is a configuration error). ``wrap`` counts one
    wrapped runner's REST calls; GraphQL calls never count, because
    the pressure the cap bounds is REST, unless the caller opts a
    board entry in (a board poll's GraphQL spends the shared bucket
    invisibly otherwise). Past the cap the wrapper raises
    ``RestBudgetSpent`` instead of calling through, so the step
    stops early and the unread rest waits for the next pass. The
    budget is per pass, not per process: the drive builds one and
    hands it to every entry's runner, then prints ``spent``. A pass
    that divides its allowance names the slice's project, so the
    sync can attribute an exhausted slice to its project instead of
    failing the pass.
    """

    def __init__(self, max_calls: int, *, project: str | None = None):
        if isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1:
            raise ValueError(f"must be a positive integer, not {max_calls!r}")
        self._max_calls = max_calls
        self._project = project
        self._spent = 0

    @property
    def max_calls(self) -> int:
        """The pass's REST call budget."""
        return self._max_calls

    @property
    def project(self) -> str | None:
        """The project this slice belongs to, or None for the whole pass."""
        return self._project

    @property
    def spent(self) -> int:
        """REST calls the pass spent through wrapped runners so far."""
        return self._spent

    @property
    def exhausted(self) -> bool:
        """Whether the pass spent its whole budget."""
        return self._spent >= self._max_calls

    def wrap(self, run, *, count_graphql=False):
        """Count ``run``'s REST calls against this budget.

        Returns a ``_CappedRun`` with the same ``(args, *rest)``
        shape: each logical REST call counts one before it runs, and
        past the cap the call raises ``RestBudgetSpent`` instead of
        running. The budget counts the wrapped call, not the
        transport attempts inside it, so a reset-wait retry that
        re-sends the same call still spends one. GraphQL calls pass
        through uncounted, unless ``count_graphql`` opts a board
        entry in: its poll's GraphQL spends the shared bucket but
        never the slice, so an opted-in call counts one like a REST
        call. The wrapper forwards the runner's not-modified signal
        (``last_not_modified``) after every success, so the paced
        caller above still earns the 304 refund through the slice.
        """
        return _CappedRun(self, run, count_graphql=count_graphql)


class _CappedRun:
    """One budget-capped runner over an injected `run` seam.

    The object `RestBudget.wrap` returns: calling it counts the call
    against the budget exactly like the old closure did, and
    `last_not_modified` carries the wrapped runner's not-modified
    signal after every success (false before the first call and after
    any error), so the paced caller above still earns the 304 refund
    through the slice. A class and not a closure because the flag is
    read back after the call: assigning it on a closure trips the
    type gate.
    """

    def __init__(self, budget, run, *, count_graphql=False):
        self._budget = budget
        self._run = run
        self._count_graphql = count_graphql
        self.last_not_modified: bool = False

    def __call__(self, args, *rest, **kwargs):
        words = [str(word) for word in (args or [])]
        run = self._run
        self.last_not_modified = False
        if (
            len(words) > 1
            and words[0] == "api"
            and words[1] == "graphql"
            and not self._count_graphql
        ):
            try:
                out = run(args, *rest, **kwargs)
            except TypeError as terr:
                if "priority" not in str(terr) or "priority" not in kwargs:
                    raise
                kwargs.pop("priority", None)
                out = run(args, *rest, **kwargs)
            self.last_not_modified = getattr(run, "last_not_modified", False) is True
            return out
        if self._budget._spent >= self._budget._max_calls:
            raise RestBudgetSpent(
                f"rest budget spent (cap {self._budget._max_calls} call(s)); "
                "stopping early, the rest carries to the next pass"
            )
        self._budget._spent += 1
        try:
            out = run(args, *rest, **kwargs)
        except TypeError as terr:
            if "priority" not in str(terr) or "priority" not in kwargs:
                raise
            kwargs.pop("priority", None)
            out = run(args, *rest, **kwargs)
        self.last_not_modified = getattr(run, "last_not_modified", False) is True
        return out


class RepoTracker(NamedTuple):
    """One ``[[repo]]`` entry's production wiring: what the passes need."""

    name: str  # the entry name, which the reports print
    tracker_repo: str  # "owner/name" the adapter talks to
    operators: list  # the entry's trusted logins
    variant: str  # "labels" | "board", as resolved
    tracker: iface.Tracker  # the built tracker


class SetupEntry(NamedTuple):
    """One ``[[repo]]`` entry's plain-data half for ``github setup``.

    The label half needs a tracker and the board half needs a spec;
    both derive from this, so no caller re-loads settings to recover
    them. ``board`` is the resolved ``[repo.board]`` table (or None
    when the entry names none), ``max_pages`` is the resolved board
    poll cap, and ``adopt_limit`` the resolved per-repo-per-pass
    adopt cap. No tracker is built here: setup builds it lazily, per
    entry, inside its loop.
    """

    name: str  # the entry name, which the reports print
    tracker_repo: str  # "owner/name" the adapter talks to
    operators: list  # the entry's trusted logins
    variant: str  # "labels" | "board", as resolved
    board: object  # the resolved board table, or None
    max_pages: int  # the resolved board poll cap
    adopt_limit: int  # the resolved per-repo-per-pass adopt cap
    hold_label: str = iface.HOLD_LABEL  # the resolved board.hold_label


def setup_entry(root, name, *, git) -> SetupEntry:
    """One entry's plain-data half, resolved the way `production_trackers` does.

    Raises ``ValueError`` when the entry cannot be resolved (unknown
    name, unusable settings, no tracker repo); the caller counts that
    as the entry's usage error and continues with the next entry.
    """
    from korapy import settings, syncli

    entries, problem = syncli.repo_operators(root, [name], git)
    if problem is not None:
        raise ValueError(problem)
    if name not in entries:
        raise ValueError(f"unknown repo {name!r} (not a [[repo]] entry in {root})")
    try:
        resolved = settings.load(root=root, repo=name)
    except settings.SettingsError as err:
        raise ValueError(str(err)) from err
    tracker_repo, operators = entries[name]
    return SetupEntry(
        name=name,
        tracker_repo=tracker_repo,
        operators=list(operators),
        variant=str(resolved["tracker.variant"]),
        board=resolved.board,
        max_pages=resolved["board.poll_pages"],
        adopt_limit=resolved["board.add_per_pass"],
        hold_label=resolved["board.hold_label"],
    )


def setup_tracker(
    entry, *, run=None, pacer=None, caller="drive", priority=gh.AGENT_PRIORITY
) -> iface.Tracker:
    """One entry's label-half tracker, built lazily inside the setup loop.

    A labels entry and a board entry with a table go through the one
    factory exactly as the passes do; a board entry with no table goes
    through as a labels entry for its label half (labels are repository
    state and need no board), while its board half goes to the
    provisioner. ``caller`` is the call-log tag the labels runner logs
    (the ``korapy github`` verbs read as ``github``, the board sweep as
    ``board``); a board entry with a table ignores it, the way the
    passes' board readers tag ``board`` at their own sites. ``priority``
    is the bucket class the labels runner draws: it defaults to the
    agent class because every caller is a setup verb (the verb modules
    never name a bucket class themselves, keeping the ``gh`` adapter
    behind this factory), spending the reserve the loop's own reads
    stop at; a board entry with a table ignores it too, its reader
    pacing on the loop class at its own sites. An unknown variant
    raises ``ValueError``.
    """
    if entry.variant == "labels" or (entry.variant == "board" and entry.board is None):
        if run is None:
            run = functools.partial(paced_run_with_reset_wait, caller=caller, priority=priority)
        return build_tracker(
            variant="labels",
            board=None,
            max_pages=entry.max_pages,
            adopt_limit=entry.adopt_limit,
            run=run,
            pacer=pacer,
        )
    return build_tracker(
        variant=entry.variant,
        board=entry.board,
        max_pages=entry.max_pages,
        adopt_limit=entry.adopt_limit,
        run=run,
        pacer=pacer,
    )


def build_tracker(
    *, variant, board, max_pages, adopt_limit=None, status_limit=None, run=None, pacer=None
) -> iface.Tracker:
    """One repo's tracker from validated settings data: the one factory.

    ``variant`` is ``resolved["tracker.variant"]``, ``board`` is the
    resolved ``[repo.board]`` table (or None), ``max_pages`` is the
    resolved ``board.poll_pages``, ``adopt_limit`` the resolved
    ``board.add_per_pass`` (None leaves the board step's adopt off),
    and ``status_limit`` the resolved ``board.status_per_pass`` (None
    leaves the board step's Status sync off). A missing ``run`` wires
    the production runners (paced REST for label mode, the raw runner
    for board mode, whose reader paces its own per-item REST); tests
    pass a fake. Unknown variants and board mode without a board table
    are refused, never run as label mode.
    """
    if variant == "labels":
        return GithubTracker(paced_run_with_reset_wait if run is None else run)
    if variant == "board":
        if board is None:
            raise ValueError(
                "tracker.variant is 'board' but no [board] table names the project board"
            )
        return BoardBackedTracker(
            board,
            gh.run if run is None else run,
            pacer=pacer,
            max_pages=max_pages,
            adopt_limit=adopt_limit,
            status_limit=status_limit,
        )
    want = ", ".join(repr(v) for v in sorted(VARIANTS))
    raise ValueError(f"unknown tracker variant {variant!r} (want one of {want})")


def board_snapshot_for(board_config, *, run, pacer=None) -> iface.BoardSnapshot:
    """One board's read-only doctor shape through the injected seam.

    The doctor's fetch: the same construction the factory uses, but the
    raw field list, the live title and the owner's board list are read
    instead of the resolved schema, so field-level rows name names.
    Tests pass a fake; production passes the raw runner.
    """
    return BoardReader(board_config, run, pacer=pacer).snapshot()


def board_issue_refs_for(board_config, *, run, pacer=None) -> set[tuple[str, int]]:
    """``(repo, number)`` on one board through the injected seam.

    The doctor's second fetch: membership only, no field values and no
    REST reads, diffed against the store's open rows. Tests pass a
    fake; production passes the raw runner.
    """
    return BoardReader(board_config, run, pacer=pacer).issue_refs()


def production_board_provisioner(*, run=None, pacer=None) -> GithubBoardProvisioner:
    """The one production wiring for board provisioning, beside ``production_trackers``.

    The provisioner needs no ``BoardConfig`` (it runs in the bootstrap
    states where no board tracker can exist yet), so this wires only the
    runner and the pacer, the same way ``build_tracker`` wires board
    mode. Tests pass fakes; production takes the defaults.
    """
    return GithubBoardProvisioner(gh.run if run is None else run, pacer=pacer)


def _paced_over(transport, priority=gh.LOOP_PRIORITY, caller="drive"):
    """The labels-mode paced runner over one transport (one pass's sharing).

    ``priority`` is the bucket class the runner draws by default: the
    pass's own trackers read as loop, the forge-action verbs as agent.
    A caller that names ``priority`` per call (the tracker's full
    listings, which take what they need) overrides it for that call.
    ``caller`` is the call-log tag the runner logs: the pass's own
    trackers read as ``drive``, the ``korapy github`` verbs as
    ``github``. Any other keyword passes through to the paced runner,
    so a caller that names one paces instead of failing on the seam.
    """

    def run(args, priority=priority, **kwargs):
        kwargs.setdefault("caller", caller)
        return paced_run_with_reset_wait(args, run=transport, priority=priority, **kwargs)

    return run


def _selected_run(
    variant,
    resolved,
    *,
    etags=None,
    carried=None,
    rest_budget=None,
    caller="drive",
    priority=gh.LOOP_PRIORITY,
):
    """The tracker's `run` seam for one entry: the transport, or None.

    None keeps the caller default (the `gh` subprocess runner): the
    board fallback without a pass budget selects it, and every
    existing fake keeps working. Labels mode without an HTTP
    transport returns the paced runner bound to the threaded caller,
    so the re-reads log apart from the loop reads. `carried` is the pass's shared transport (built with the
    pass's etags); with one, every http entry shares it, so the pass
    costs one token subprocess and one keep-alive set. Without one this
    builds one transport, shared when the caller threads it through
    every entry. Labels mode wraps the transport in the paced runner;
    board mode passes it raw (the board reader paces its own GraphQL
    and per-item REST at its own site). `etags` is ignored when
    `carried` is given. `rest_budget` (None counts nothing) wraps the
    entry's runner, so the pass's REST spend lands on one budget no
    matter the mode or transport; a board entry's GraphQL counts
    too, since its poll spends the shared bucket past the slice
    otherwise. `caller` is the call-log tag the
    paced labels runner logs (board mode tags `board` at its own
    sites). `priority` is the bucket class the labels runner draws
    (loop for the drive pass's own trackers, agent for the operator
    verbs that spend the reserve); board mode ignores it, the way it
    ignores `caller`. The import stays local: this
    module loads under `settings`, so a top-level transport import
    would cycle.
    """
    from korapy.github import transport as ghtransport

    if not ghtransport.http_selected(resolved):
        if variant == "labels":
            runner = functools.partial(paced_run_with_reset_wait, caller=caller, priority=priority)
            if rest_budget is None:
                return runner
            # The paced labels runner spends the shared bucket but
            # never the slice, so a labels project would keep its
            # slice whole while draining the bucket past the other
            # projects: count its REST calls against it, the way the
            # transport path counts every call through the wrapped
            # runner. Labels mode issues no GraphQL here, so only
            # REST counts.
            return rest_budget.wrap(runner)
        if rest_budget is None or variant != "board":
            return None
        # The raw `gh` runner counts nothing, so the pass budget would
        # never spend: count the board reader's calls (its per-item
        # REST and its poll's GraphQL alike) against it, the way the
        # transport path counts every call through the wrapped
        # runner.
        return rest_budget.wrap(gh.run, count_graphql=True)
    if carried is None:
        carried = ghtransport.HttpTransport(etags=etags)
    if rest_budget is not None:
        carried = rest_budget.wrap(carried, count_graphql=variant == "board")
    if variant == "board":
        return carried
    return _paced_over(carried, priority, caller=caller)


def _agent_run(args, caller="github", **kwargs):
    """One forge-action call over the production runner, on the agent class.

    The `korapy github` verbs spend the reserve the loop's own reads
    stop at, so a productive call never loses to bookkeeping reads.
    `caller` is the call-log tag the runner logs, shared by every
    retried line including the reset read; the `korapy github` verbs
    log `github`, apart from the loop reads' `drive`.
    """
    return paced_run_with_reset_wait(args, priority=gh.AGENT_PRIORITY, caller=caller, **kwargs)


def production_forge(*, run=None, caller="github"):
    """One forge over the production paced runner, for the `korapy github` verbs.

    The verbs take plain `owner/name` spellings instead of entries, so no
    settings resolution runs; the forge is still the shared paced runner
    with the reset-wait retry, the way an in-process caller waits. Verb
    calls draw the agent class, spending the reserve. `caller` is the
    call-log tag the forge logs (REST and the review-threads GraphQL
    read alike), so `gh-calls` attributes each verb on its own; the
    `korapy github` verbs log `github`, apart from the loop reads'
    `drive`. Tests pass a fake forge to the verbs instead.
    """
    from korapy.github import transport as ghtransport

    if run is None and ghtransport.http_selected():
        carried = ghtransport.HttpTransport()
        return github_forge.GithubForge(
            _paced_over(carried, gh.AGENT_PRIORITY, caller=caller),
            graphql_run=carried,
            caller=caller,
            priority=gh.AGENT_PRIORITY,
        )
    if run is None:
        run = functools.partial(_agent_run, caller=caller)
    return github_forge.GithubForge(run, caller=caller, priority=gh.AGENT_PRIORITY)


def production_tracker(*, run=None) -> iface.Tracker:
    """One labels-mode tracker over the production paced runner.

    The verbs read and write labels through the plain REST tracker, never
    a board mapping, so one labels tracker serves every verb; the drive
    pass reuses this same factory for its linked pull-label reads instead
    of building a second tracker for the same fact (passing a wrapped run
    so those reads spend the pass's REST slice and log the pass's caller).
    Verb calls draw the agent class, spending the reserve. Tests pass a
    fake tracker to the verbs instead.
    """
    from korapy.github import transport as ghtransport

    if run is None and ghtransport.http_selected():
        return GithubTracker(
            _paced_over(ghtransport.HttpTransport(), gh.AGENT_PRIORITY, caller="github")
        )
    return GithubTracker(_agent_run if run is None else run)


def production_rate_limit(*, run=None) -> dict:
    """The live `rate_limit` reading as plain data, for the `rate-limit` verb.

    One REST read on the agent class through the shared paced runner,
    spending the reserve like the other `korapy github` verbs. Tests
    pass a fake reader to the verb instead.
    """
    from korapy.github.retry import read_rate_limit

    return read_rate_limit(_agent_run if run is None else run)


def production_trackers(
    root,
    names,
    *,
    git,
    entries=None,
    etags=None,
    carried=None,
    rest_budget=None,
    caller="drive",
    priority=gh.LOOP_PRIORITY,
) -> tuple[dict[str, RepoTracker], str | None]:
    """``({entry name: RepoTracker}, None)`` for one ops root, or ``({}, problem)``.

    Resolves each entry once through the shared ``repo_operators`` and
    the settings resolver, then builds each tracker through the one
    factory. ``names`` are entry names, already defaulted by the caller.
    ``entries`` is the root's already-resolved ``{name: (tracker repo,
    operators)}`` entries: with it the pass shares its one resolution
    instead of resolving again; with none, the builder resolves its
    own. ``etags`` is the store-backed etag mapping the transport
    revalidates against (None keeps one pass-local memory map): the
    drive pass threads its store, so conditional reads survive across
    passes. ``carried`` is the pass's shared transport; with one, every
    http entry shares it, so the pass costs one token subprocess and
    one keep-alive set. Without one the call builds one transport,
    shared by its own entries (``etags`` is ignored when ``carried``
    is given). ``rest_budget`` (None counts nothing) wraps each
    entry's runner, so the pass's REST spend lands on one budget.
    ``caller`` is the call-log tag the paced labels runner logs (the
    drive pass reads as ``drive``); board mode tags ``board`` at its
    own sites. ``priority`` is the bucket class the labels runners
    draw: the drive pass keeps the loop default, while the operator
    verbs (`sync`, `mirror`, `profile`, `decision`) name the agent
    class, spending the reserve the loop's own reads stop at. A board
    entry ignores it: its reader paces its own GraphQL and per-item
    REST on the loop class at its own sites, so a board-variant repo
    still fails fast at the loop reserve even for an operator verb.
    """
    from korapy import settings, syncli
    from korapy.github import transport as ghtransport

    if entries is None:
        entries, problem = syncli.repo_operators(root, list(names), git)
        if problem is not None:
            return {}, problem
    mapping: dict[str, RepoTracker] = {}
    shared = carried
    for name in names:
        if name not in entries:
            return {}, f"unknown repo {name!r} (not a [[repo]] entry in {root})"
        try:
            resolved = settings.load(root=root, repo=name)
        except settings.SettingsError as err:
            return {}, str(err)
        tracker_repo, operators = entries[name]
        variant = resolved["tracker.variant"]
        if shared is None and ghtransport.http_selected(resolved):
            shared = ghtransport.HttpTransport(etags=etags)
        try:
            tracker = build_tracker(
                variant=variant,
                board=resolved.board,
                max_pages=resolved["board.poll_pages"],
                adopt_limit=resolved["board.add_per_pass"],
                status_limit=resolved["board.status_per_pass"],
                run=_selected_run(
                    variant,
                    resolved,
                    etags=etags,
                    carried=shared,
                    rest_budget=rest_budget,
                    caller=caller,
                    priority=priority,
                ),
            )
        except (ValueError, settings.SettingsError) as err:
            return {}, f"[[repo]] {name}: {err}"
        mapping[name] = RepoTracker(
            name=name,
            tracker_repo=tracker_repo,
            operators=list(operators),
            variant=str(variant),
            tracker=tracker,
        )
    return mapping, None
