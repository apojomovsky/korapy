"""The forge interface: branches, pull requests, their state, merges.

Only the adapters (today: GitHub through ``gh``) know provider URLs or
API shapes. Everything else takes a ``Forge`` object. Nothing here
imports ``gh`` or knows a provider's URL layout.
"""

from typing import NamedTuple, Protocol

#: Pull request states, as the forge reports them.
OPEN = "open"
MERGED = "merged"
CLOSED = "closed"

#: The default-branch reading while checks are still running: at
#: least one check run has not completed and none completed red.
#: Running is unknown, never red: like None (no signal at all) it
#: never pauses the drive gate, but unlike None it is reported as
#: still running so the pass shows a busy branch is being watched.
RUNNING = "running"


class ForgeError(Exception):
    """The forge could not be reached or answered something unusable.

    A missing pull request is a ``ForgeError`` too, never ``None``:
    callers fail closed. Exit code 3 through the CLI: a remote or
    service unreachable.
    """

    exit_code = 3


class ForgeExists(ForgeError):
    """The repository already exists: the create lost a race.

    A subclass of ``ForgeError`` so callers that do not handle the race
    still fail closed. Exit code 2 through the CLI: race lost, the same
    code ``launch`` uses when a ticket is already live.
    """

    exit_code = 2


class ForgeRefused(ForgeError):
    """The forge answered fine but refused the operation.

    A refused merge (a closed PR, a moved head) is a gate saying no,
    not an unreachable remote. A subclass of ``ForgeError`` so callers
    that do not handle the refusal still fail closed. Exit code 1
    through the CLI: nothing to do or a gate said no.
    """

    exit_code = 1


class PullRequest(NamedTuple):
    repo: str  # "owner/name" as the forge names it
    number: int
    state: str  # "open" | "merged" | "closed"
    base_ref: str  # the branch the PR targets
    base_sha: str  # the tip of base_ref, fetched fresh
    head_ref: str
    head_sha: str
    author: str
    from_fork: bool
    labels: tuple[str, ...]
    checks_state: str  # "passing" | "failing" | "pending" on the head SHA
    merge_sha: str | None  # the merge commit once merged, else None
    # Epoch seconds of the pull request's creation, else 0.0: the
    # timeline reads the pull step's open time from here, never from a
    # sync stamp. A missing or null stamp reads as unknown, never a
    # guess. Fakes set it explicitly, like the checks count below.
    opened_at: float = 0.0
    # How many checks on the head SHA are still running. Fakes set it
    # explicitly; the adapter leaves the default and reports the live
    # count through `pending_checks` instead.
    checks_pending: int = 0
    # The PR body text, for the objectives check. The adapter fills it
    # from the same single-PR read (never a second call); a missing or
    # null body reads as empty and the objectives row fails closed.
    # Fakes set it explicitly.
    body: str = ""
    # The raw provider merge state (`dirty`, `behind`, `unknown`,
    # `clean`, ...), from the same single-PR read. The loop's
    # no-checks repair reads it directly; the merge gate keeps reading
    # the derived `checks_state`. Empty when the adapter predates the
    # field. Fakes set it explicitly.
    merge_state: str = ""


class BranchCheck(NamedTuple):
    """One failed check on a default-branch head, as plain data.

    The per-job identity behind the wake's `branch-red` signal:
    `workflow` names the workflow or app that ran the check (the
    provider's app slug, so the same check name under different apps
    never collapses to one key), `check` the check name,
    `conclusion` the completed conclusion (`failure`, `timed_out`,
    ...; None while still running, which never lists), `head_sha`
    the head the run tested, `run_url` the run's page, `run_id` the
    provider run id, and `completed_at` the raw completion stamp
    (None while still running). Only completed failures are returned.
    """

    repo: str  # "owner/name" as the forge names it
    head_sha: str
    workflow: str
    check: str
    conclusion: str | None
    run_url: str
    run_id: int
    completed_at: str | None


class BranchChecks(NamedTuple):
    """The failed checks of one default-branch head, as plain data.

    `checks` holds one entry per failed check: entries dedupe by
    `(workflow, check)` with any completed failure winning, so the
    rows agree with `default_branch_green` on what read red (a
    failed attempt lists beside its in-flight rerun and beside its
    passed rerun alike); an empty `checks` on a complete listing
    means no completed failure, so a red verdict then is a
    status-red head. `complete` reports whether every page was read
    (a truncated listing reports its red keys seen so far with
    `complete` False, the same fail-closed shape as
    `pulls_index.complete`, so a prefix never reads as settled).
    """

    checks: tuple[BranchCheck, ...]
    complete: bool


class ReviewThreads(NamedTuple):
    """One PR's review threads and review decision, as plain data.

    `unresolved` counts threads whose resolved state reads false;
    `unknown` counts threads whose state could not be read, plus one
    when the listing was truncated past the first page (the remainder
    is unproven). `change_requested` is True when the forge reports an
    unanswered change request, False when it reports none, and None
    when the decision itself is unreadable. The merge gate fails
    closed on any nonzero `unknown` and on a None decision.
    """

    unresolved: int
    unknown: int
    change_requested: bool | None


class Forge(Protocol):
    """Branches on the remote, pull requests, their state, merges.

    The remote-repository side (`current_user`, `repo_exists`,
    `create_repo`, `repo_empty`, `clone_url`, `describe_create`) lets
    `new --create-remote` stay provider-neutral: only the adapters know
    provider URL shapes or command syntax.
    """

    def current_user(self) -> str:
        """The authenticating user's login, fresh. Raises ``ForgeError``
        when the forge is unreachable or answers something unusable."""
        ...

    def repo_exists(self, repo: str) -> bool:
        """Whether ``owner/name`` exists on the forge. A missing repo is
        ``False``; anything else unusable raises ``ForgeError``."""
        ...

    def create_repo(self, owner: str, name: str, *, private: bool = True) -> str:
        """Create ``owner/name`` and return its clone URL.

        Private by default. An already-existing repo is ``ForgeExists``
        (the pre-check raced); any other failure is ``ForgeError``."""
        ...

    def repo_empty(self, repo: str) -> bool:
        """Whether ``owner/name`` holds zero refs. The adoption proof for
        ``--resume``: only a check that succeeds and reports empty reads
        as empty. A failed check raises ``ForgeError``, never ``False``."""
        ...

    def clone_url(self, repo: str) -> str:
        """The clone URL of ``owner/name``. Raises ``ForgeError`` when
        the forge is unreachable, the repo is missing, or the answer is
        unusable."""
        ...

    def describe_create(self, name: str, owner: str | None = None, *, private: bool = True) -> str:
        """The exact create command `--create-remote` would run, as text.

        Pure: it never calls the runner. ``owner`` is omitted when the
        operator did not give one (the provider fills in the current
        user); a malformed name or owner is ``ForgeError``, so callers
        map it to a usage error without any network read.
        """
        ...

    def pull_request(self, repo: str, number: int) -> PullRequest:
        """One pull request, fetched fresh. Raises ``ForgeError`` when
        the forge is unreachable, the answer is unusable, or the PR is
        missing."""
        ...

    def pending_checks(self, repo: str, sha: str) -> int:
        """How many checks on ``sha`` are still running. Raises
        ``ForgeError`` when the forge is unreachable or answers
        something unusable. A separate, optional read: it only
        decorates a pending checks row and never changes the verdict.
        Implementations written before this read joined the protocol
        may omit it; the merge verb degrades to the count-less pending
        message, the same as a failed count read."""
        ...

    def total_checks(self, repo: str, sha: str) -> int:
        """How many checks (statuses plus check runs) exist on ``sha``.

        Raises ``ForgeError`` when the forge is unreachable or answers
        something unusable. The loop's no-checks repair reads it to
        tell a head with no checks at all (zero) from one with checks
        still running or already finished. Implementations written
        before this read joined the protocol may omit it; the repair
        then skips the ticket instead of guessing."""
        ...

    def review_threads(self, repo: str, number: int) -> ReviewThreads:
        """One PR's review threads and review decision, as plain data.

        One read, taken only when a merge is evaluated: the drive
        never pays it per pass or per ticket, only inside a merge
        attempt. Raises ``ForgeError`` when the forge is unreachable,
        the PR is missing, or the answer is unusable; unreadable
        thread states and a truncated listing count as ``unknown``
        (never as resolved), and an unreadable decision reads as
        None, so the caller fails closed. Only the adapters know
        provider shapes; everything else takes this object.
        """
        ...

    def changed_files(self, repo: str, number: int) -> tuple[str, ...]:
        """The paths one PR touches, oldest first, as plain data.

        One paged listing, taken only when a merge is evaluated, for
        the tests-in-place row. Raises ``ForgeError`` when the forge
        is unreachable, the PR is missing, or the answer is unusable;
        an empty answer reads as no files (never as tested), so the
        caller fails closed. Only the adapters know provider shapes.
        """
        ...

    def pr_index(self, repo: str) -> dict[str, str]:
        """Every pull request ever opened against ``repo``, keyed by
        head branch name, valued ``"open"`` | ``"merged"`` | ``"closed"``.
        Raises ``ForgeError`` when the forge is unreachable or answers
        something unusable."""
        ...

    def default_branch_green(self, repo: str) -> bool | str | None:
        """Whether ``repo``'s default branch is green. Raises ``ForgeError``
        when the forge is unreachable or answers something unusable.

        True reads as passing checks on the default branch head;
        False reads as a completed failure (a completed check run
        with a non-green conclusion, a failure or error combined
        state, or a posted status that finished red). ``RUNNING``
        reads as checks still in flight with no completed failure:
        unknown, never red. None reads as no signal at all (neither
        a status nor a check run on the head), which is neither green
        nor red. The head alone decides: earlier commits are never
        consulted. Only the adapters know provider shapes."""
        ...

    def branch_checks(self, repo: str) -> BranchChecks:
        """The failed checks on ``repo``'s default-branch head.

        The per-job identity behind ``default_branch_green``'s red:
        one entry per failed check with its workflow or app name,
        check name, head SHA, run URL and conclusion, deduped by
        ``(workflow, check)`` with any completed failure winning, so
        the rows agree with the red verdict on a complete listing (an
        empty complete listing means the red came from the combined
        status). ``complete`` is False past the page bound, with the
        red keys seen so far, so a prefix never reads as settled.
        Raises ``ForgeError`` when the forge is unreachable or answers
        something unusable. Only the adapters know provider shapes."""
        ...

    def merge(self, repo: str, number: int, *, head_sha: str, method: str) -> str:
        """Merge PR ``number`` and return the merge commit SHA.

        ``method`` is ``"squash"`` or ``"merge"``: the verb resolves it
        from the project's ``merge.method`` setting and carries it here.
        Anything else is ``ForgeError``. Refuses with ``ForgeRefused``
        unless the PR is open at ``head_sha``, with one exception: a
        PR already merged at the pinned head (merge-if-not-merged)
        returns its recorded merge SHA instead of refusing, so a
        retried merge converges; a merged PR whose head moved past
        the pin, or with no recorded merge SHA, still refuses.
        Raises ``ForgeError`` when the forge is unreachable or
        answers something unusable.
        Only the adapters call ``gh`` or know provider shapes. For a
        merge commit the adapter verifies the merge commit's parents
        include ``head_sha``; anything else is unverified
        (``ForgeError``), never returned.
        """
        ...

    def linked_issues(self, body: str) -> list[int]:
        """Ticket numbers a PR body links: closes first, then refs. Pure.

        The forge's reading of korapy's PR-body convention: close
        keywords (`Closes #N`) name the acceptance ticket, `Refs #N`
        lines a partial win; both count as links. Merge and takeoff
        read the link through here, never through a provider helper,
        so only the adapters know the reference syntax.
        """
        ...

    def has_review_section(self, body: str) -> bool:
        """Whether a PR body carries a non-empty review-gate record. Pure.

        The forge's reading of korapy's `## Review` convention: a
        review heading with non-blank text after it. Merge and takeoff
        read the record through here, never through a provider helper.
        """
        ...
