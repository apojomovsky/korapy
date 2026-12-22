"""The GitHub forge adapter: pull requests through the REST API.

The only module besides ``korapy.github.gh`` that knows GitHub's URL
and response shapes. The ``gh`` runner is injected (``run(args)`` returns
stdout, raises on failure); production passes ``korapy.github.gh``'s
runner, tests pass a fake. Nothing here imports ``gh``: the seam stays
a plain callable so a fake needs no subprocess.

Reads use the REST API only, except one: the review-threads read,
which the REST budget cannot answer (resolved state is GraphQL-only),
goes through one GraphQL query and the shared GraphQL bucket, only
when a merge is evaluated.
"""

import json
import re
from urllib.parse import quote

from korapy import forge, paths
from korapy.github import gh

#: One page of the PR list; the maximum the endpoint serves.
PER_PAGE = 100

#: Check-runs pages one `branch_checks` call reads before reporting
#: incomplete. Past five full pages (500 runs) the head is
#: pathological; the enumeration stops and reports the red keys seen
#: so far with `complete` False, so a prefix never reads as settled.
BRANCH_CHECK_RUNS_MAX_PAGES = 5

_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[^/\s]+/[^/\s]+")


def is_repo_name(text):
    """Whether `text` is an `owner/name` the forge can look up. The one definition."""
    return isinstance(text, str) and _REPO.fullmatch(text) is not None


_SCP = re.compile(r"^(?:[^@/:]+@)?github\.com:(.+)$", re.IGNORECASE)
_URL = re.compile(r"^(?:https?|ssh|git)://(?:[^@/]+@)?([^/]+)/(.+)$", re.IGNORECASE)


def _shape(text):
    return forge.ForgeError(f"unusable forge answer: {text}")


def _merged(payload):
    """Whether a PR object (single or list item) is merged."""
    return gh.is_merged_pull(payload)


def _pr_state(payload):
    """``"open"`` | ``"merged"`` | ``"closed"`` for a PR object."""
    if _merged(payload):
        return forge.MERGED
    state = payload.get("state")
    if state == "open":
        return forge.OPEN
    if state == "closed":
        return forge.CLOSED
    raise _shape(f"unknown PR state {state!r}")


def _sha(value, field):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise _shape(f"bad {field} {value!r}")
    return value


def _parse_created_at(payload, number):
    """Epoch seconds of the pull request's creation, else 0.0.

    A missing or null ``created_at`` reads as unknown (the timeline
    then leaves the pull open time out); anything else short of a
    timestamp is a ``ForgeError``, never a guess. A naive stamp reads
    as UTC, the queue's resolved-stamp rule, so both spellings agree.
    """
    import datetime

    text = payload.get("created_at")
    if text is None:
        return 0.0
    if not isinstance(text, str):
        raise _shape(f"PR {number} has a malformed created_at {text!r}")
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        raise _shape(f"PR {number} has a malformed created_at {text!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        raise _shape(f"PR {number} has a malformed created_at {text!r}") from None


#: The provider states where the head is not green but no action can
#: turn it green by waiting: the merge gate refuses until the branch
#: is updated, reviewed, or fixed. Only ``clean`` reads as passing and
#: only ``unknown`` (the provider has not finished computing) reads as
#: pending; anything unnamed is a ``ForgeError``, never a guess.
_FAILING_MERGEABLE = frozenset({"blocked", "behind", "unstable", "dirty", "draft", "has_hooks"})

#: Check-run conclusions that read as green on the default branch.
#: ``success`` is the passing run; ``neutral`` and ``skipped`` are the
#: provider's non-failing terminal states (a skipped job never fails
#: the branch). Anything else completed (``failure``, ``timed_out``,
#: ``cancelled``, ``action_required``, ``startup_failure``, ``stale``)
#: reads as red, never as green.
_GREEN_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})

#: The run ``status`` words that read as still running. Anything else
#: but ``completed`` is an uninterpretable provider word: it reads as
#: an unusable answer (``ForgeError``), never as running, so a typo
#: or a new enum value fails closed instead of opening the gate.
_IN_FLIGHT_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})


def _checks_state(payload, number):
    """``"passing"`` | ``"failing"`` | ``"pending"`` for a PR object."""
    raw = payload.get("mergeable_state")
    if raw == "clean":
        return "passing"
    if raw == "unknown":
        return "pending"
    if isinstance(raw, str) and raw in _FAILING_MERGEABLE:
        return "failing"
    raise _shape(f"PR {number} has an unusable checks state {raw!r}")


def _pending_checks(payload, label):
    """How many check runs on the head SHA are still running.

    A run counts while its `status` is in ``_IN_FLIGHT_STATUSES``;
    a `completed` run never counts, and any other status word is an
    unusable answer (``ForgeError``), never a guess: the count shares
    the one in-flight reading with ``_check_runs_green``, so a typo
    or a new provider word fails closed instead of inflating the
    merge wait advice. Anything but a list of objects with a known
    `status` is an unusable answer (``ForgeError``), never a zero
    guess: a missing count would report a live wait as settled.
    """
    if not isinstance(payload, dict):
        raise _shape(f"check runs on {label} are not an object")
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        raise _shape(f"check runs on {label} are not a list")
    pending = 0
    for run in runs:
        status = run.get("status") if isinstance(run, dict) else None
        if not isinstance(status, str):
            raise _shape(f"check run on {label} has no status")
        if status == "completed":
            continue
        if status not in _IN_FLIGHT_STATUSES:
            raise _shape(f"check run on {label} has an unusable status {status!r}")
        pending += 1
    return pending


def _posted_statuses(payload, label):
    """How many commit statuses the combined status answer carries.

    The provider never reflects check runs in the combined status,
    so an empty list means the answer carries no status signal and
    the check runs decide the verdict instead. Anything but a list
    (or a usable integer total) is an unusable answer
    (``ForgeError``), never a zero guess that would hand the verdict
    to the runs on a broken answer.
    """
    statuses = payload.get("statuses")
    if isinstance(statuses, list):
        return len(statuses)
    total = payload.get("total_count")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        return total
    raise _shape(f"branch status for {label} has no status list")


def _status_red(payload, label):
    """Whether the combined status answer already refuses the branch.

    ``failure`` and ``error`` are red. ``success`` leaves the verdict
    to the check runs. A ``pending`` or ``expected`` answer is red
    only when one posted status already finished red (``failure`` or
    ``error``); a pending answer whose posted statuses are all still
    waiting carries no completed failure, so the check runs decide
    instead. A pending or expected answer with no inspectable status
    list (an opaque ``total_count`` with no per-status states) is
    ``ForgeError``: red needs a proven completed failure, and the
    gate pauses on unreadable either way, so only the reading (red
    versus unreadable) changes. Anything else (an unknown combined
    state, or a posted status with no usable state) is ``ForgeError``,
    never a guess.
    """
    state = payload.get("state")
    if state in ("failure", "error"):
        return True
    if state == "success":
        return False
    if state in ("pending", "expected"):
        statuses = payload.get("statuses")
        if isinstance(statuses, list):
            for status in statuses:
                sub = status.get("state") if isinstance(status, dict) else None
                if sub in ("failure", "error"):
                    return True
                if not isinstance(sub, str):
                    raise _shape(f"branch status for {label} has a bad status entry")
            return False
        raise _shape(f"branch status for {label} has no status list")
    raise _shape(f"branch status for {label} is {state!r}")


def _check_runs_green(payload, label):
    """The check-run verdict for one page: True, False, or None.

    True reads as every run on the page completed green (a completed
    run counts only when its ``conclusion`` is in
    ``_GREEN_CONCLUSIONS``); False reads as a completed run with any
    other conclusion (a failure is a failure, even beside runs still
    in flight); None reads as at least one run still running
    (``status`` in ``_IN_FLIGHT_STATUSES``) with no completed red.
    An empty run list reads as True for the page (vacuously green):
    the caller (``_branch_runs_green``) maps zero runs across all
    pages to None, leaving the verdict to the combined status, so
    only a head with no status signal either reads as unknown and
    never pauses the gate. Every entry is validated before any red
    verdict, so the reading never depends on entry order: a page
    mixing a red run with garbage reads as unusable either way.
    Anything but a list of objects with a known ``status`` (and,
    when completed, a string ``conclusion``) is an unusable answer
    (``ForgeError``), never a guess.
    """
    if not isinstance(payload, dict):
        raise _shape(f"check runs on {label} are not an object")
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        raise _shape(f"check runs on {label} are not a list")
    running = False
    red = False
    for run in runs:
        if not isinstance(run, dict):
            raise _shape(f"check run on {label} is not an object")
        status = run.get("status")
        if not isinstance(status, str):
            raise _shape(f"check run on {label} has no status")
        if status == "completed":
            conclusion = run.get("conclusion")
            if not isinstance(conclusion, str):
                raise _shape(f"check run on {label} has no conclusion")
            if conclusion not in _GREEN_CONCLUSIONS:
                red = True
        elif status in _IN_FLIGHT_STATUSES:
            running = True
        else:
            raise _shape(f"check run on {label} has an unusable status {status!r}")
    if red:
        return False
    return None if running else True


def _branch_check_workflow(run):
    """The workflow or app name of one check run (pure).

    The provider app's slug, else its name; anything else reads as
    `"check"`. Lenient on purpose: this names the row, never the
    verdict, so a missing app never fails the enumeration.
    """
    app = run.get("app")
    if isinstance(app, dict):
        for key in ("slug", "name"):
            value = app.get(key)
            if isinstance(value, str) and value:
                return value
    return "check"


def _branch_check_stamp(text, label):
    """Epoch seconds of one completion stamp, else None (pure).

    Null reads as still running and sorts below any timestamp, so a
    running rerun never wins over a completed entry under one key. A
    non-null stamp must parse (fail closed); a naive stamp reads as
    UTC, like every other provider stamp.
    """
    import datetime

    if text is None:
        return None
    if not isinstance(text, str):
        raise _shape(f"check run on {label} has an unusable completed_at {text!r}")
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.datetime.fromisoformat(candidate)
    except ValueError:
        raise _shape(f"check run on {label} has an unusable completed_at {text!r}") from None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    try:
        return moment.timestamp()
    except (OverflowError, OSError, ValueError):
        raise _shape(f"check run on {label} has an unusable completed_at {text!r}") from None


def _parse_branch_check(run, repo, label):
    """One check-runs entry to its dedupe key and ordering facts (pure).

    Returns `(key, order, entry, red)`: `key` is `(workflow, check)`,
    `order` is `(has stamp, stamp, run id)` with a missing stamp
    below any timestamp so page order never decides, `entry` the
    `BranchCheck`, and `red` whether it is a completed failure. A
    completed run needs a string conclusion outside the green set and
    a parsable stamp; a running run carries neither. Anything
    malformed is `ForgeError`, never a guess.
    """
    if not isinstance(run, dict):
        raise _shape(f"check run on {label} is not an object")
    status = run.get("status")
    if not isinstance(status, str):
        raise _shape(f"check run on {label} has no status")
    if status != "completed" and status not in _IN_FLIGHT_STATUSES:
        raise _shape(f"check run on {label} has an unusable status {status!r}")
    check_id = run.get("id")
    if isinstance(check_id, bool) or not isinstance(check_id, int):
        raise _shape(f"check run on {label} has no run id")
    head_sha = run.get("head_sha")
    _sha(head_sha, f"check run on {label} head")
    name = run.get("name")
    if not isinstance(name, str) or not name:
        raise _shape(f"check run on {label} has no check name")
    url = run.get("html_url")
    if not isinstance(url, str) or not url:
        raise _shape(f"check run on {label} has no run url")
    if status == "completed":
        conclusion = run.get("conclusion")
        if not isinstance(conclusion, str):
            raise _shape(f"check run on {label} has no conclusion")
        stamp = _branch_check_stamp(run.get("completed_at"), label)
        if stamp is None:
            raise _shape(f"completed check run on {label} has no completion stamp")
        red = conclusion not in _GREEN_CONCLUSIONS
    else:
        conclusion, stamp, red = None, None, False
    workflow = _branch_check_workflow(run)
    entry = forge.BranchCheck(
        repo=repo,
        head_sha=head_sha,
        workflow=workflow,
        check=name,
        conclusion=conclusion,
        run_url=url,
        run_id=check_id,
        completed_at=run.get("completed_at"),
    )
    return (workflow, name), (stamp is not None, stamp or 0.0, check_id), entry, red


def _merge_sha(payload, number, state):
    """The merge commit SHA once merged, else ``None``.

    An open PR may carry a preview merge commit; only a merged PR
    reports the SHA the verify step ties to the pinned head. A merged
    PR with no recorded SHA reads as ``None`` (a malformed non-null
    one is still a shape error): the merge verb fails closed on the
    ``None`` instead of returning a SHA it cannot name.
    """
    if state != forge.MERGED:
        return None
    recorded = payload.get("merge_commit_sha")
    if recorded is None:
        return None
    return _sha(recorded, f"PR {number} merge sha")


def _merge_parent_shas(payload, number):
    """The parent SHAs of a merge-commit response, else ``ForgeError``.

    Anything but a dict holding a list of ``{"sha": ...}`` dicts with
    full SHAs is an unusable answer, never a guess.
    """
    if not isinstance(payload, dict):
        raise _shape(f"PR {number} merge commit is not an object")
    parents = payload.get("parents")
    if not isinstance(parents, list):
        raise _shape(f"PR {number} merge commit has no parent list")
    shas = []
    for parent in parents:
        sha = parent.get("sha") if isinstance(parent, dict) else None
        shas.append(_sha(sha, f"PR {number} merge parent"))
    return shas


def _parse_pull(payload, number):
    """A single-PR response to a ``PullRequest``. Raises ``ForgeError``
    on anything that is not the expected shape, never a guess."""
    if not isinstance(payload, dict):
        raise _shape(f"PR {number} is not an object")
    if not isinstance(payload.get("number"), int) or payload.get("number") != number:
        raise _shape(f"PR number is {payload.get('number')!r}, want {number}")
    base = payload.get("base")
    head = payload.get("head")
    if not isinstance(base, dict) or not isinstance(head, dict):
        raise _shape(f"PR {number} has no base/head objects")
    base_repo = base.get("repo") or {}
    head_repo = head.get("repo")
    base_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
    if not isinstance(base_name, str) or not _REPO.fullmatch(base_name):
        raise _shape(f"PR {number} has no base repo name")
    if head_repo is not None:
        if not isinstance(head_repo, dict):
            raise _shape(f"PR {number} has a malformed head repo")
        head_name = head_repo.get("full_name")
        if not isinstance(head_name, str) or not _REPO.fullmatch(head_name):
            raise _shape(f"PR {number} has no head repo name")
    else:
        head_name = None
    user = payload.get("user") or {}
    author = user.get("login") if isinstance(user, dict) else None
    if not isinstance(author, str) or not author:
        raise _shape(f"PR {number} has no author login")
    body = payload.get("body")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise _shape(f"PR {number} has a malformed body")
    labels = payload.get("labels")
    if labels is None:
        names: list[str] = []
    else:
        if not isinstance(labels, list):
            raise _shape(f"PR {number} labels are not a list")
        names = []
        for label in labels:
            name = label.get("name") if isinstance(label, dict) else None
            if not isinstance(name, str):
                raise _shape(f"PR {number} has a malformed label")
            names.append(name)
    if not isinstance(base.get("ref"), str) or not base["ref"]:
        raise _shape(f"PR {number} has no base ref")
    if not isinstance(head.get("ref"), str) or not head["ref"]:
        raise _shape(f"PR {number} has no head ref")
    state = _pr_state(payload)
    raw_mergeable = payload.get("mergeable_state")
    merge_state = raw_mergeable if isinstance(raw_mergeable, str) else ""
    return forge.PullRequest(
        repo=base_name,
        number=number,
        state=state,
        base_ref=base["ref"],
        base_sha=_sha(base.get("sha"), "base sha"),
        head_ref=head["ref"],
        head_sha=_sha(head.get("sha"), "head sha"),
        author=author,
        from_fork=head_name is None or head_name != base_name,
        labels=tuple(names),
        checks_state=_checks_state(payload, number),
        merge_sha=_merge_sha(payload, number, state),
        body=body,
        opened_at=_parse_created_at(payload, number),
        merge_state=merge_state,
    )


def _parse_index_item(item):
    """``(head branch, state)`` for one PR-list entry."""
    if not isinstance(item, dict):
        raise _shape(f"PR list entry is not an object: {item!r}")
    head = item.get("head") or {}
    ref = head.get("ref") if isinstance(head, dict) else None
    if not isinstance(ref, str) or not ref:
        raise _shape("PR list entry has no head ref")
    return ref, _pr_state(item)


def _check_create_shape(owner, name) -> tuple[str, str]:
    """``(owner, name)`` for a remote create, else ``ForgeError``.

    The name follows the one rule every repo-named path shares
    (``paths.plain_repo_name``); the owner holds no slash or
    whitespace. The check is fail-closed and pure, so callers map it
    to a usage error without any network read.
    """
    if not isinstance(owner, str) or not owner or "/" in owner or any(ch.isspace() for ch in owner):
        raise _shape(f"bad owner {owner!r}")
    if not paths.plain_repo_name(name):
        raise _shape(f"bad name {name!r}")
    return owner, name


#: gh's missing-repo answer. The status matches inside its parentheses,
#: so a port number like 4040 never reads as missing.
_NOT_FOUND_RE = re.compile(r"\(HTTP 404\)", re.IGNORECASE)


def _is_not_found(err):
    """Whether a failed `gh` call answered repo-not-found (else unreachable).

    Only gh's own shape counts: an unauthorized answer (a 401 or 403)
    reads as unreachable, never as missing.
    """
    return _NOT_FOUND_RE.search(str(err)) is not None


def is_not_found(err):
    """Whether a failed forge call answered missing (a 404), else unreachable.

    The `korapy github` verbs map a missing pull request to exit 1 through
    this, never exit 3: the provider answered, so nothing is unreachable.
    The 404 shape stays in the adapter; no verb re-derives it.
    """
    return _is_not_found(err)


def _is_already_exists(err):
    """Whether a failed `gh repo create` lost a race to an existing repo."""
    return "already exists" in str(err).lower()


#: The merge endpoint's refusal answers. The provider documents 405 (the
#: merge cannot be performed: the PR was merged or closed, or a rule
#: blocks it) and 409 (a sha was sent and the head no longer matches)
#: for ``PUT pulls/{n}/merge``. Anything else (a dead connection, a 403,
#: a 404, a 422) reads as unreachable, never as a refusal. The status
#: matches inside its parentheses, so a port number never reads as one.
_MERGE_REFUSED_RE = re.compile(r"\(HTTP (405|409)\)", re.IGNORECASE)


def _is_merge_refused(err):
    """Whether a failed merge PUT is a provider refusal (else unreachable)."""
    return _MERGE_REFUSED_RE.search(str(err)) is not None


#: One query for the merge gate's comments row: the PR's review
#: threads (resolved state is GraphQL-only) beside its review
#: decision, first page only. A truncated listing reads as unknown
#: downstream, never as resolved.
_THREADS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewDecision
      reviewThreads(first: 100) {
        nodes { isResolved }
        pageInfo { hasNextPage }
      }
    }
  }
}"""


def _parse_threads(data, number):
    """A GraphQL threads answer to a ``ReviewThreads``. Fail-closed.

    The envelope must hold the PR; a missing PR is ``ForgeError``
    like a missing REST read. Unreadable per-thread states and a
    truncated page count as ``unknown`` (never resolved); only
    ``CHANGES_REQUESTED`` reads as a change request, quiet decisions
    (``APPROVED``, ``REVIEW_REQUIRED``, or none reported) read as
    none, and anything else unparsable reads as unknown.
    """
    if not isinstance(data, dict):
        raise _shape(f"PR {number} threads answer is not an object")
    repository = data.get("repository")
    if not isinstance(repository, dict):
        raise _shape(f"PR {number} threads answer has no repository")
    pr = repository.get("pullRequest")
    if pr is None:
        raise forge.ForgeError(f"no such PR: {number}")
    if not isinstance(pr, dict):
        raise _shape(f"PR {number} threads answer is not an object")
    decision = pr.get("reviewDecision")
    if decision == "CHANGES_REQUESTED":
        change_requested: bool | None = True
    elif decision in ("APPROVED", "REVIEW_REQUIRED", None):
        change_requested = False
    elif isinstance(decision, str):
        change_requested = None
    else:
        raise _shape(f"PR {number} has an unusable review decision {decision!r}")
    threads = pr.get("reviewThreads")
    if not isinstance(threads, dict):
        raise _shape(f"PR {number} has no review threads")
    nodes = threads.get("nodes")
    if not isinstance(nodes, list):
        raise _shape(f"PR {number} review threads are not a list")
    page = threads.get("pageInfo")
    if not isinstance(page, dict) or not isinstance(page.get("hasNextPage"), bool):
        raise _shape(f"PR {number} review threads have no page info")
    unresolved = 0
    unknown = 0
    for node in nodes:
        resolved = node.get("isResolved") if isinstance(node, dict) else None
        if resolved is True:
            continue
        if resolved is False:
            unresolved += 1
        else:
            unknown += 1
    if page["hasNextPage"]:
        unknown += 1
    return forge.ReviewThreads(unresolved, unknown, change_requested)


def _parse_changed_file(item, number):
    """One changed-file entry to its path, else ``ForgeError``."""
    if not isinstance(item, dict):
        raise _shape(f"PR {number} changed file is not an object: {item!r}")
    name = item.get("filename")
    if not isinstance(name, str) or not name:
        raise _shape(f"PR {number} changed file has no filename: {item!r}")
    return name


def _default_ref(run, repo):
    """The quoted default-branch ref of ``repo`` (one resolver).

    The gate and the per-job enumeration both resolve through it,
    so their listings never diverge by resolution, only by read
    time. Raises ``ForgeError``, never a guess.
    """
    if not _REPO.fullmatch(repo or ""):
        raise forge.ForgeError(f"unusable forge repo {repo!r}")
    owner, name = repo.split("/", 1)
    try:
        branch = gh.default_branch(owner, name, gh_run=run)
    except Exception as err:
        raise forge.ForgeError(f"forge unreachable for {repo}: {err}") from err
    if not branch:
        raise forge.ForgeError(f"unusable default branch for {repo}")
    return quote(branch, safe="")


def _check_runs_payload(get, repo, ref, page):
    """One validated check-runs page for the default-branch head.

    The one shared page-reader the gate verdict and the per-job
    enumeration both page through (doc 35, section 8, T1): fetching
    and shape-checking live here, so a malformed page fails both
    readers the same way. Returns the payload dict; the red verdict
    (any completed non-green run) and the per-key failed rows derive
    from it separately, and agree on a complete listing by design.
    """
    try:
        payload = json.loads(
            get(f"repos/{repo}/commits/{ref}/check-runs?per_page={PER_PAGE}&page={page}")
        )
    except forge.ForgeError:
        raise
    except Exception as err:
        raise forge.ForgeError(f"unusable branch check runs for {repo}: {err}") from err
    if not isinstance(payload, dict):
        raise _shape(f"check runs on {repo} are not an object")
    runs = payload.get("check_runs")
    if not isinstance(runs, list):
        raise _shape(f"check runs on {repo} are not a list")
    return payload


class GithubForge:
    """``korapy.forge.Forge`` over ``gh api`` REST calls."""

    def __init__(
        self,
        run,
        pacer=None,
        graphql_run=None,
        caller="drive",
        priority=gh.LOOP_PRIORITY,
    ):
        """``run(args)`` returns stdout and raises when ``gh`` fails.

        ``pacer`` meters the one GraphQL read (the review threads);
        None reads the machine-wide bucket. ``graphql_run`` runs that
        read (``gh.run`` by default, so the host shim paces it by its
        arguments); tests inject a fake alongside the pacer.
        ``caller`` names the call-log tag the review-threads read
        logs, so ``gh-calls`` attributes the verb that spent it.
        ``priority`` is the bucket class the review-threads read
        draws: loop reads stop at the reserve, agent and forge-action
        forges spend it.
        """
        self._run = run
        self._pacer = pacer
        self._graphql_run = gh.run if graphql_run is None else graphql_run
        self._caller = caller
        self._priority = priority

    def current_user(self) -> str:
        try:
            payload = json.loads(self._get("user"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable forge user: {err}") from err
        login = payload.get("login") if isinstance(payload, dict) else None
        if not isinstance(login, str) or not login:
            raise _shape(f"bad forge user {payload!r}")
        return login

    def repo_exists(self, repo: str) -> bool:
        """Whether `owner/name` exists, with one blind spot: the API answers
        a private repository the token cannot see with 404, the same as a
        missing one, so such a repo reads as `False` and the pre-check
        passes. Behavior is unchanged (the adapter cannot tell the two
        apart); the create then reports the already-exists failure."""
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            self._run(["api", f"repos/{repo}"])
        except Exception as err:
            if is_not_found(err):
                return False
            raise forge.ForgeError(f"forge unreachable: {err}") from err
        return True

    def create_repo(self, owner: str, name: str, *, private: bool = True) -> str:
        owner, name = _check_create_shape(owner, name)
        target = f"{owner}/{name}"
        visibility = "--private" if private else "--public"
        try:
            self._run(["repo", "create", target, visibility])
        except Exception as err:
            if _is_already_exists(err):
                raise forge.ForgeExists(f"remote {target} already exists: {err}") from err
            raise forge.ForgeError(f"forge unreachable: {err}") from err
        return self.clone_url(target)

    def repo_empty(self, repo: str) -> bool:
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            branches = json.loads(self._get(f"repos/{repo}/branches"))
            tags = json.loads(self._get(f"repos/{repo}/tags"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable empty check for {repo}: {err}") from err
        if not isinstance(branches, list):
            raise _shape(f"bad branches for {repo}: {branches!r}")
        if not isinstance(tags, list):
            raise _shape(f"bad tags for {repo}: {tags!r}")
        return not branches and not tags

    def clone_url(self, repo: str) -> str:
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            payload = json.loads(self._get(f"repos/{repo}"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable forge repo {repo}: {err}") from err
        url = payload.get("clone_url") if isinstance(payload, dict) else None
        if not isinstance(url, str) or not url:
            raise _shape(f"bad clone url for {repo}: {payload!r}")
        return url

    def describe_create(self, name: str, owner: str | None = None, *, private: bool = True) -> str:
        if owner is None:
            _check_create_shape("owner", name)
        else:
            _check_create_shape(owner, name)
        visibility = "--private" if private else "--public"
        target = f"{owner}/{name}" if owner else name
        return f"gh repo create {target} {visibility}"

    def _get(self, path):
        try:
            return self._run(["api", path])
        except Exception as err:
            raise forge.ForgeError(f"forge unreachable: {err}") from err

    def pull_request(self, repo: str, number: int) -> forge.PullRequest:
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            payload = json.loads(self._get(f"repos/{repo}/pulls/{number}"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable answer for PR {number}: {err}") from err
        return _parse_pull(payload, number)

    def pending_checks(self, repo: str, sha: str) -> int:
        """How many check runs on ``sha`` are still running.

        A separate, optional read: the merge verb calls it only to
        decorate a pending checks row, never to change the verdict. A
        run counts while its ``status`` is in ``_IN_FLIGHT_STATUSES``;
        any other non-``completed`` word is an unusable answer, which
        the merge verb degrades to the count-less pending message.
        The read takes one page of up to 100 runs; a head with more
        runs reports a lower bound, never a guess beyond the page.
        """
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            head = _sha(sha, "head sha")
        except forge.ForgeError:
            raise
        try:
            payload = json.loads(
                self._get(f"repos/{repo}/commits/{head}/check-runs?per_page={PER_PAGE}")
            )
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable check runs on {head}: {err}") from err
        return _pending_checks(payload, head)

    def total_checks(self, repo: str, sha: str) -> int:
        """How many checks (statuses plus check runs) exist on ``sha``.

        The combined status plus every check-runs page: a head with no
        signal at all reads as zero. A malformed page is ``ForgeError``,
        never a zero guess.
        """
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            head = _sha(sha, "head sha")
        except forge.ForgeError:
            raise
        try:
            status_payload = json.loads(self._get(f"repos/{repo}/commits/{head}/status"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable branch status for {head}: {err}") from err
        if not isinstance(status_payload, dict):
            raise _shape(f"branch status for {head} is not an object")
        total = _posted_statuses(status_payload, head)
        page = 1
        while True:
            try:
                payload = json.loads(
                    self._get(
                        f"repos/{repo}/commits/{head}/check-runs?per_page={PER_PAGE}&page={page}"
                    )
                )
            except forge.ForgeError:
                raise
            except Exception as err:
                raise forge.ForgeError(f"unusable check runs on {head}: {err}") from err
            if not isinstance(payload, dict):
                raise _shape(f"check runs on {head} are not an object")
            runs = payload.get("check_runs")
            if not isinstance(runs, list):
                raise _shape(f"check runs on {head} are not a list")
            total += len(runs)
            if len(runs) < PER_PAGE:
                return total
            page += 1

    def review_threads(self, repo: str, number: int) -> forge.ReviewThreads:
        """One PR's review threads and review decision, as plain data.

        One GraphQL read (resolved state is GraphQL-only), taken only
        when a merge is evaluated. The shared GraphQL bucket meters
        it; a rate limit waits out the reported reset through the
        reset-wait retry, like every other GraphQL read. The read
        draws the forge's bucket class: loop forges stop at the
        reserve, agent and forge-action forges spend it.
        """
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        owner, name = repo.split("/", 1)
        try:
            data = gh.graphql_with_reset_wait(
                _THREADS_QUERY,
                run=self._graphql_run,
                pacer=self._pacer,
                caller=self._caller,
                priority=self._priority,
                owner=owner,
                name=name,
                number=number,
            )
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"forge unreachable: {err}") from err
        return _parse_threads(data, number)

    def changed_files(self, repo: str, number: int) -> tuple[str, ...]:
        """The paths one PR touches, oldest first, as plain data.

        Pages ``pulls/{n}/files`` until a short page ends the list. A
        missing or malformed page is a ``ForgeError``, never a partial
        listing: a truncated diff would read tested files as absent
        and block a ready merge, or worse, read an untested diff as
        covered.
        """
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        names: list[str] = []
        page = 1
        while True:
            try:
                payload = json.loads(
                    self._get(f"repos/{repo}/pulls/{number}/files?per_page={PER_PAGE}&page={page}")
                )
            except forge.ForgeError:
                raise
            except Exception as err:
                raise forge.ForgeError(f"unusable changed files for PR {number}: {err}") from err
            if not isinstance(payload, list):
                raise _shape(f"PR {number} changed files page {page} is not a list")
            for item in payload:
                names.append(_parse_changed_file(item, number))
            if len(payload) < PER_PAGE:
                return tuple(names)
            page += 1

    def merge(self, repo: str, number: int, *, head_sha: str, method: str) -> str:
        """Merge PR ``number`` pinned to ``head_sha`` with ``method``.

        The pin travels in the merge call itself, so the provider
        merges exactly the approved head or nothing. The fresh
        post-merge read must report ``merged`` with the reported merge
        SHA tied to that head; anything else fails closed because the
        merge happened but is unverified. For a merge commit the merge
        commit's parents must include the pinned head: a merge that
        kept other commits is unverified, never returned. A PR that is
        not open at the pinned head is ``ForgeRefused``, never merged.
        """
        if method not in ("squash", "merge"):
            raise forge.ForgeError(f"unsupported merge method {method!r}")
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        _sha(head_sha, "head sha")
        current = self.pull_request(repo, number)
        if current.state == forge.MERGED:
            # Merge-if-not-merged: already landed at the pinned head
            # converges on the recorded SHA instead of refusing, so a
            # retried merge returns instead of doubling. A moved head
            # or a missing SHA fails closed as a refusal.
            if current.head_sha != head_sha:
                raise forge.ForgeRefused(f"PR {number} head moved: want {head_sha}")
            if current.merge_sha is None:
                raise forge.ForgeRefused(f"PR {number} is merged with no recorded merge sha")
            if method == "merge":
                self._check_merge_parents(repo, number, current.merge_sha, head_sha)
            return current.merge_sha
        if current.state != forge.OPEN:
            raise forge.ForgeRefused(f"PR {number} is {current.state}, nothing to merge")
        if current.head_sha != head_sha:
            raise forge.ForgeRefused(f"PR {number} head moved: want {head_sha}")
        try:
            raw = self._run(
                [
                    "api",
                    "-X",
                    "PUT",
                    f"repos/{repo}/pulls/{number}/merge",
                    "-f",
                    f"merge_method={method}",
                    "-f",
                    f"sha={head_sha}",
                ]
            )
        except Exception as err:
            if _is_merge_refused(err):
                raise forge.ForgeRefused(f"PR {number} merge refused: {err}") from err
            raise forge.ForgeError(f"forge unreachable during merge of PR {number}: {err}") from err
        try:
            payload = json.loads(raw)
        except Exception as err:
            raise forge.ForgeError(f"unusable merge answer for PR {number}: {err}") from err
        if not isinstance(payload, dict) or payload.get("merged") is not True:
            raise _shape(f"PR {number} merge was not accepted")
        reported = _sha(payload.get("sha"), f"PR {number} merge sha")
        verified = self.pull_request(repo, number)
        if verified.state != forge.MERGED or verified.merge_sha != reported:
            raise forge.ForgeError(f"PR {number} merge unverified: want {reported}")
        if method == "merge":
            self._check_merge_parents(repo, number, reported, head_sha)
        return reported

    def _check_merge_parents(self, repo: str, number: int, reported: str, head_sha: str) -> None:
        """Require the merge commit's parents to include the pinned head.

        A squash reads no commit (its post-merge tie is the merged
        state plus the reported SHA); a merge commit proves the
        provider kept the approved head by parenting it. Anything else
        is unverified (``ForgeError``), never a refusal: the merge
        happened but is unproven.
        """
        try:
            payload = json.loads(self._get(f"repos/{repo}/commits/{reported}"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable merge commit answer for PR {number}: {err}") from err
        if head_sha not in _merge_parent_shas(payload, number):
            raise forge.ForgeError(
                f"PR {number} merge unverified: {head_sha} is no parent of {reported}"
            )

    def pr_index(self, repo: str) -> dict[str, str]:
        """``{head branch: state}`` for every PR ever opened on ``repo``.

        Pages ``state=all`` until a short page ends the list. A missing
        or malformed page is a ``ForgeError``, never a partial index: a
        truncated index would read merged branches as unknown and keep
        what the pass should delete.
        """
        if not _REPO.fullmatch(repo or ""):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        index: dict[str, str] = {}
        page = 1
        while True:
            try:
                payload = json.loads(
                    self._get(f"repos/{repo}/pulls?state=all&per_page={PER_PAGE}&page={page}")
                )
            except forge.ForgeError:
                raise
            except Exception as err:
                raise forge.ForgeError(f"unusable PR list page {page}: {err}") from err
            if not isinstance(payload, list):
                raise _shape(f"PR list page {page} is not a list")
            for item in payload:
                ref, state = _parse_index_item(item)
                index[ref] = state
            if len(payload) < PER_PAGE:
                return index
            page += 1

    def default_branch_green(self, repo: str) -> bool | str | None:
        """The default-branch reading for ``repo``: green, red, running, or unknown.

        Resolves the default branch through the repo object (one
        repo-object read per repository per pass), then reads
        its combined commit status and its check runs. The status
        ``failure`` and ``error`` read as red, as does a ``pending``
        or ``expected`` answer with a posted status that already
        finished red; a pending answer with no completed failure
        carries no status signal (the status endpoint never reflects
        check runs), so the check runs decide instead. A completed
        check run with a non-green conclusion reads as red (a failure
        is a failure, even beside runs still in flight); runs all
        still in flight with no completed red read as running
        (``forge.RUNNING``): unknown, never red. ``success`` needs
        green check runs too. A head with no signal at all (a status
        with no posted statuses, and no check runs) reads as unknown
        (None): neither green nor red, so the gate stays open while
        reporting it; a ``success`` status with no posted statuses and
        no check runs carries no signal either, so silent CI removal
        cannot reopen the gate unnoticed. Only the head is read:
        earlier commits are never consulted. The check-runs listing
        pages to a short page, so a head with more runs than one page
        holds never reads settled
        off a truncated prefix. A missing branch, an empty answer, an
        unknown state or an unusable page is ``ForgeError``, never a
        guess.
        """
        ref = _default_ref(self._run, repo)
        try:
            payload = json.loads(self._get(f"repos/{repo}/commits/{ref}/status"))
        except forge.ForgeError:
            raise
        except Exception as err:
            raise forge.ForgeError(f"unusable branch status for {repo}: {err}") from err
        if not isinstance(payload, dict):
            raise _shape(f"branch status for {repo} is not an object")
        if _status_red(payload, repo):
            return False
        runs_green = self._branch_runs_green(repo, ref)
        if runs_green is not None:
            return runs_green
        if payload.get("state") == "success" and _posted_statuses(payload, repo) > 0:
            return True
        return None

    def _branch_runs_green(self, repo, ref):
        """The check-run verdict for the default-branch head.

        Pages the check-runs listing to a short page: True when every
        run completed green, False on the first completed red (a
        failure is a failure, so paging keeps reading past running
        pages), ``forge.RUNNING`` when runs are still in flight with
        no completed red, None when no runs exist at all (only the
        status verdict can still turn that green). A malformed page is
        ``ForgeError``, never a guess.
        """
        page = 1
        seen = 0
        running = False
        while True:
            payload = _check_runs_payload(self._get, repo, ref, page)
            verdict = _check_runs_green(payload, repo)
            if verdict is False:
                return False
            if verdict is None:
                running = True
            seen += len(payload["check_runs"])
            if len(payload["check_runs"]) < PER_PAGE:
                if not seen:
                    return None
                return forge.RUNNING if running else True
            page += 1

    def branch_checks(self, repo: str) -> forge.BranchChecks:
        """The failed checks on the default-branch head, deduped per job.

        Resolves the default branch through the repo object (one read
        per call), then pages the head's check-runs listing through
        the shared page-reader to a short page (past
        ``BRANCH_CHECK_RUNS_MAX_PAGES`` full pages it stops with
        ``complete`` False). Every entry is validated before any
        red verdict, so the reading never depends on entry order;
        entries dedupe by ``(workflow, check)`` with any completed
        failure beating green and running entries (latest failure
        wins by greatest ``completed_at``, tie-break the greater run
        id), so the enumeration agrees with ``default_branch_green``
        on a complete listing: empty with ``complete`` True means no
        completed failure, and a red verdict then is a status-red
        head. Only completed failures list; a malformed page is
        ``ForgeError``, never a guess.
        """
        ref = _default_ref(self._run, repo)
        best: dict[tuple[str, str], tuple[tuple[bool, float, int], forge.BranchCheck, bool]] = {}
        complete = True
        page = 1
        while True:
            payload = _check_runs_payload(self._get, repo, ref, page)
            for run in payload["check_runs"]:
                key, order, entry, red = _parse_branch_check(run, repo, repo)
                prev = best.get(key)
                if prev is None or (red, order) > (prev[2], prev[0]):
                    best[key] = (order, entry, red)
            if len(payload["check_runs"]) < PER_PAGE:
                break
            if page >= BRANCH_CHECK_RUNS_MAX_PAGES:
                complete = False
                break
            page += 1
        failed = sorted(
            (entry for _, entry, red in best.values() if red),
            key=lambda entry: (entry.workflow, entry.check, entry.run_id),
        )
        return forge.BranchChecks(checks=tuple(failed), complete=complete)

    def linked_issues(self, body: str) -> list[int]:
        """Ticket numbers a PR body links: closes first, then refs. Pure.

        The single reader every gate uses: the close-keyword and
        `Refs` syntax stays in ``korapy.github.gh``, this method only
        carries it onto the forge interface.
        """
        return gh.body_linked_issue_numbers(body or "")

    def has_review_section(self, body: str) -> bool:
        """Whether a PR body carries a non-empty review-gate record. Pure.

        The single reader every gate uses: the review-section syntax
        stays in ``korapy.github.gh``, this method only carries it
        onto the forge interface.
        """
        return gh.has_review_record(body or "")


def repo_from_remote_url(url):
    """``owner/name`` from a GitHub remote URL, else ``None``.

        Accepts ``git@github.com:owner/name(.git)`` and
    ``https://``/``ssh://``/``git://`` URLs on ``github.com``. Any other
        remote (another host, a local path) is not a forge repo.
    """
    text = (url or "").strip()
    if not text:
        return None
    match = _SCP.match(text)
    if match:
        path = match.group(1)
    else:
        match = _URL.match(text)
        if not match or match.group(1).lower() != "github.com":
            return None
        path = match.group(2)
    path = path.rstrip("/").removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    repo = f"{parts[0]}/{parts[1]}"
    return repo if _REPO.fullmatch(repo) else None


def origin_repo(cwd, run):
    """``owner/name`` from the clone's ``origin`` remote, else ``None``.

    ``run(args, cwd)`` is the git seam. Nothing derivable (no origin,
    an unparsable URL, a non-GitHub remote) reads as ``None`` so the
    caller falls back to an empty index, never a guess.
    """
    try:
        proc = run(["remote", "get-url", "origin"], cwd)
    except Exception:
        return None
    if proc is None or getattr(proc, "returncode", 1) != 0:
        return None
    return repo_from_remote_url((getattr(proc, "stdout", "") or "").strip())
