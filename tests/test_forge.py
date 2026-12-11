"""Tests for the forge interface and its GitHub adapter.

No test calls a real `gh`, the network, or real state dirs: the adapter
takes its runner as an argument and every test injects a fake.
`FakeForge` is the shared in-memory forge other test modules import.
"""

import json
import unittest
from typing import Any
from unittest import mock

from korapy import forge, paths
from korapy.github import forge as ghforge
from korapy.github import gh

BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40
OTHER_SHA = "c" * 40
MERGE_SHA = "d" * 40


def make_pr(number=7, repo="acme/lib", **overrides):
    fields: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "state": "open",
        "base_ref": "master",
        "base_sha": BASE_SHA,
        "head_ref": "feat/7-x",
        "head_sha": HEAD_SHA,
        "author": "reviewer-1",
        "from_fork": False,
        "labels": (),
        "checks_state": "passing",
        "checks_pending": 0,
        "merge_sha": None,
    }
    fields.update(overrides)
    return forge.PullRequest(**fields)


class FakeForge:
    """In-memory forge for tests: canned PRs plus a branch index.

    The remote side (`current_user`, `repo_exists`, `create_repo`,
    `repo_empty`, `clone_url`, `describe_create`) is in-memory too:
    `repos` maps `"owner/name"` to a dict with `private`, `empty` and
    `url`. `fail` names methods that raise `ForgeError` (unreachable)
    and `race` names `"owner/name"` repos whose create raises
    `ForgeExists` even though the pre-check missed them.
    """

    def __init__(
        self,
        pulls=(),
        index=None,
        *,
        user="operator",
        repos=None,
        fail=(),
        race=(),
        threads=None,
        files=None,
        branch_green=None,
        commits=None,
    ):
        self.pulls = {(pr.repo, pr.number): pr for pr in pulls}
        self.commits = {sha: tuple(parents) for sha, parents in dict(commits or {}).items()}
        self.index = dict(index or {})
        self.requested = []
        self.pending_requested = []
        self.threads_requested = []
        self.files_requested = []
        self.branch_requested = []
        self.user = user
        self.repos = dict(repos or {})
        self.fail = set(fail)
        self.race = set(race)
        self.threads = dict(threads or {})
        self.files = {key: tuple(value) for key, value in dict(files or {}).items()}
        self.branch_green = dict(branch_green or {})
        self.created = []
        self.calls = []

    def pull_request(self, repo, number):
        self.requested.append((repo, number))
        try:
            return self.pulls[(repo, number)]
        except KeyError:
            raise forge.ForgeError(f"no such PR: {repo}#{number}") from None

    def pending_checks(self, repo, sha):
        """The canned running-check count for the PR at ``sha``.

        Derived from the stored pull requests so merge tests can set
        the count through ``make_pr(checks_pending=...)`` without a
        second seam. ``fail={"pending_checks"}`` raises instead, so
        the merge core can prove it degrades to the count-less message.
        """
        self.pending_requested.append((repo, sha))
        self._fail("pending_checks")
        if not ghforge.is_repo_name(repo):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        ghforge._sha(sha, "head sha")
        for (stored_repo, _), pr in self.pulls.items():
            if stored_repo == repo and pr.head_sha == sha:
                count = pr.checks_pending
                if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                    raise forge.ForgeError(f"unusable pending count for {sha}")
                return count
        return 0

    def review_threads(self, repo, number):
        """The staged threads for a canned PR, clear when unstaged.

        A missing PR is ``ForgeError``, like ``pull_request``: callers
        fail closed. ``fail={"review_threads"}`` raises instead, so the
        merge core can prove an unreadable read blocks the merge.
        """
        self.threads_requested.append((repo, number))
        self._fail("review_threads")
        if not ghforge.is_repo_name(repo):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        if (repo, number) not in self.pulls:
            raise forge.ForgeError(f"no such PR: {repo}#{number}")
        return self.threads.get((repo, number), forge.ReviewThreads(0, 0, False))

    def changed_files(self, repo, number):
        """The staged paths for a canned PR, empty when unstaged.

        Empty reads as no files (never as tested), so the merge core
        fails closed unless the test stages a diff. A missing PR is
        ``ForgeError``; ``fail={"changed_files"}`` raises instead.
        """
        self.files_requested.append((repo, number))
        self._fail("changed_files")
        if not ghforge.is_repo_name(repo):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        if (repo, number) not in self.pulls:
            raise forge.ForgeError(f"no such PR: {repo}#{number}")
        return self.files.get((repo, number), ())

    def linked_issues(self, body):
        """Ticket numbers a body links, through the shared syntax.

        The fake reads the same ``gh`` helpers as the adapter, so
        gate tests prove the gates, never a second parsing.
        """
        return gh.body_linked_issue_numbers(body or "")

    def has_review_section(self, body):
        """Whether a body carries a review record, through the shared syntax."""
        return gh.has_review_record(body or "")

    def merge(self, repo, number, *, head_sha, method):
        """Merge a canned PR, refusing like the adapter does.

        A refused merge is ``ForgeRefused``; a malformed repo, head, or
        method is ``ForgeError``, raised before any lookup, as in the
        adapter. The merged PR is stamped ``merged`` with ``MERGE_SHA``
        so tests can verify the post-merge read. For the merge-commit
        method the fake re-verifies the merge commit's parents like the
        adapter does (``commits`` stages ``{sha: parents}`` for
        pre-merged PRs; a fresh merge records its own commit with the
        PR's base and head as parents): a commit whose parents skip
        the pinned head, or one the fake never recorded, is
        ``ForgeError``, never a refusal.
        """
        self.calls.append(("merge", repo, number, head_sha, method))
        self._fail("merge")
        if method not in ("squash", "merge"):
            raise forge.ForgeError(f"unsupported merge method {method!r}")
        if not ghforge.is_repo_name(repo):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        ghforge._sha(head_sha, "head sha")
        try:
            pr = self.pulls[(repo, number)]
        except KeyError:
            raise forge.ForgeError(f"no such PR: {repo}#{number}") from None
        if pr.state == forge.MERGED:
            if pr.head_sha != head_sha:
                raise forge.ForgeRefused(f"PR {number} head moved: want {head_sha}")
            if pr.merge_sha is None:
                raise forge.ForgeRefused(f"PR {number} is merged with no recorded merge sha")
            if method == "merge":
                self._check_merge_parents(number, pr.merge_sha, head_sha)
            return pr.merge_sha
        if pr.state != forge.OPEN:
            raise forge.ForgeRefused(f"PR {number} is {pr.state}, nothing to merge")
        if pr.head_sha != head_sha:
            raise forge.ForgeRefused(f"PR {number} head moved: want {head_sha}")
        self.pulls[(repo, number)] = pr._replace(state=forge.MERGED, merge_sha=MERGE_SHA)
        if method == "merge":
            self.commits[MERGE_SHA] = (pr.base_sha, head_sha)
            self._check_merge_parents(number, MERGE_SHA, head_sha)
        return MERGE_SHA

    def _check_merge_parents(self, number, sha, head_sha):
        """Require the recorded merge commit's parents to include the head.

        The fake's analog of the adapter's commit read: an unrecorded
        commit, or parents skipping the pinned head, is ``ForgeError``,
        never a refusal, as in production.
        """
        try:
            parents = self.commits[sha]
        except KeyError:
            raise forge.ForgeError(
                f"PR {number} merge unverified: no recorded parents for {sha}"
            ) from None
        shas = [ghforge._sha(parent, f"PR {number} merge parent") for parent in parents]
        if head_sha not in shas:
            raise forge.ForgeError(
                f"PR {number} merge unverified: {head_sha} is no parent of {sha}"
            )

    def pr_index(self, repo):
        self.requested.append((repo,))
        return dict(self.index)

    def default_branch_green(self, repo):
        """The canned default-branch state, counting every read.

        Staged through ``branch_green={repo: bool | None | RUNNING}``;
        None stages no signal at all (unknown, like the adapter when
        the status carries nothing and no check runs exist), and
        ``forge.RUNNING`` stages checks still in flight (running,
        like the adapter when no run completed red but some run has
        not completed). A missing repo or
        ``fail={"default_branch_green"}`` raises ``ForgeError`` so
        callers fail closed, like the adapter on an unreadable read.
        """
        self.branch_requested.append(repo)
        self._fail("default_branch_green")
        if not ghforge.is_repo_name(repo):
            raise forge.ForgeError(f"unusable forge repo {repo!r}")
        try:
            staged = self.branch_green[repo]
        except KeyError:
            raise forge.ForgeError(f"no branch status for {repo}") from None
        if staged is None:
            return None
        if staged == forge.RUNNING:
            return forge.RUNNING
        return bool(staged)

    def _fail(self, name):
        if name in self.fail:
            raise forge.ForgeError(f"forge unreachable during {name}")

    def current_user(self):
        self.calls.append(("current_user",))
        self._fail("current_user")
        if isinstance(self.user, Exception):
            raise self.user
        return self.user

    def repo_exists(self, repo):
        self.calls.append(("repo_exists", repo))
        self._fail("repo_exists")
        return repo in self.repos

    def create_repo(self, owner, name, *, private=True):
        self.calls.append(("create_repo", owner, name, private))
        self._fail("create_repo")
        repo = f"{owner}/{name}"
        if repo in self.repos or repo in self.race:
            raise forge.ForgeExists(f"remote {repo} already exists")
        url = f"https://example.com/{repo}.git"
        self.repos[repo] = {"private": private, "empty": True, "url": url}
        self.created.append((owner, name, private))
        return self.clone_url(repo)

    def repo_empty(self, repo):
        self.calls.append(("repo_empty", repo))
        self._fail("repo_empty")
        try:
            return self.repos[repo]["empty"]
        except KeyError:
            raise forge.ForgeError(f"no such repo: {repo}") from None

    def clone_url(self, repo):
        self.calls.append(("clone_url", repo))
        self._fail("clone_url")
        try:
            return self.repos[repo]["url"]
        except KeyError:
            raise forge.ForgeError(f"no such repo: {repo}") from None

    def describe_create(self, name, owner=None, *, private=True):
        self.calls.append(("describe_create", name, owner, private))
        if owner is None:
            if not paths.plain_repo_name(name):
                raise forge.ForgeError(f"unusable forge name {name!r}")
        else:
            if (
                not isinstance(owner, str)
                or not owner
                or "/" in owner
                or any(ch.isspace() for ch in owner)
            ):
                raise forge.ForgeError(f"unusable forge owner {owner!r}")
            if not paths.plain_repo_name(name):
                raise forge.ForgeError(f"unusable forge name {name!r}")
        visibility = "--private" if private else "--public"
        target = f"{owner}/{name}" if owner else name
        return f"gh repo create {target} {visibility}"


def pr_payload(number=7, **overrides):
    payload = {
        "number": number,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "mergeable_state": "clean",
        "merge_commit_sha": None,
        "user": {"login": "author-1"},
        "labels": [{"name": "triage"}],
        "base": {
            "ref": "master",
            "sha": BASE_SHA,
            "repo": {"full_name": "acme/lib"},
        },
        "head": {
            "ref": "feat/7-x",
            "sha": HEAD_SHA,
            "repo": {"full_name": "acme/lib"},
        },
    }
    payload.update(overrides)
    return payload


class FakeRun:
    """A fake `gh` runner: path suffix to a JSON payload or an error."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        assert args[:1] == ["api"]
        path = args[1]
        answer = self.responses[path]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)


class PullRequestTest(unittest.TestCase):
    def fetch(self, payload, number=7, repo="acme/lib"):
        run = FakeRun({f"repos/{repo}/pulls/{number}": payload})
        return ghforge.GithubForge(run).pull_request(repo, number), run

    def test_open_pr_same_repo(self):
        pr, run = self.fetch(pr_payload())
        self.assertEqual(
            pr,
            forge.PullRequest(
                repo="acme/lib",
                number=7,
                state="open",
                base_ref="master",
                base_sha=BASE_SHA,
                head_ref="feat/7-x",
                head_sha=HEAD_SHA,
                author="author-1",
                from_fork=False,
                labels=("triage",),
                checks_state="passing",
                checks_pending=0,
                merge_sha=None,
                merge_state="clean",
            ),
        )
        self.assertEqual(run.calls, [["api", "repos/acme/lib/pulls/7"]])

    def test_opened_at_parses(self):
        import datetime

        pr, run = self.fetch(pr_payload(created_at="2026-10-28T12:00:00Z"))
        self.assertEqual(
            pr.opened_at,
            datetime.datetime(2026, 10, 28, 12, tzinfo=datetime.timezone.utc).timestamp(),
        )
        self.assertEqual(run.calls, [["api", "repos/acme/lib/pulls/7"]])

    def test_missing_created_at_reads_unknown(self):
        pr, _ = self.fetch(pr_payload())
        self.assertEqual(pr.opened_at, 0.0)

    def test_malformed_created_at_raises(self):
        with self.assertRaises(forge.ForgeError):
            self.fetch(pr_payload(created_at="yesterday"))

    def test_fork_pr_counts_as_fork(self):
        payload = pr_payload()
        payload["head"]["repo"] = {"full_name": "someone/lib"}
        pr, _ = self.fetch(payload)
        self.assertTrue(pr.from_fork)
        self.assertEqual(pr.repo, "acme/lib")

    def test_missing_head_repo_counts_as_fork(self):
        payload = pr_payload()
        payload["head"]["repo"] = None
        pr, _ = self.fetch(payload)
        self.assertTrue(pr.from_fork)

    def test_merged_pr_from_merged_at(self):
        payload = pr_payload(
            state="closed",
            merged_at="2026-10-01T00:00:00Z",
            merge_commit_sha=MERGE_SHA,
        )
        pr, _ = self.fetch(payload)
        self.assertEqual(pr.state, "merged")
        self.assertEqual(pr.merge_sha, MERGE_SHA)

    def test_merged_pr_from_merged_flag(self):
        payload = pr_payload(state="closed", merged=True, merge_commit_sha=MERGE_SHA)
        pr, _ = self.fetch(payload)
        self.assertEqual(pr.state, "merged")
        self.assertEqual(pr.merge_sha, MERGE_SHA)

    def test_closed_unmerged_pr(self):
        payload = pr_payload(state="closed")
        pr, _ = self.fetch(payload)
        self.assertEqual(pr.state, "closed")

    def test_missing_pr_is_forge_error(self):
        missing = FakeRun({"repos/acme/lib/pulls/9": RuntimeError("gh exited 1")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(missing).pull_request("acme/lib", 9)
        self.assertEqual(missing.calls, [["api", "repos/acme/lib/pulls/9"]])

    def test_runner_failure_is_forge_error(self):
        run = FakeRun({"repos/acme/lib/pulls/7": RuntimeError("boom")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).pull_request("acme/lib", 7)

    def test_malformed_answers_are_forge_error(self):
        bad = [
            "not json",
            ["a", "list"],
            {"state": "open"},
            pr_payload(number=8),
            {**pr_payload(), "state": "draft"},
            {**pr_payload(), "base": {"ref": "master"}},
            {**pr_payload(), "head": {"ref": "x", "sha": HEAD_SHA, "repo": {}}},
            {**pr_payload(), "user": {}},
            {**pr_payload(), "labels": [{"name": 3}]},
            {**pr_payload(), "labels": "triage"},
        ]
        base = pr_payload()
        base["base"]["sha"] = "short"
        bad.append(base)
        for payload in bad:
            with self.subTest(payload=payload):
                run = FakeRun({"repos/acme/lib/pulls/7": payload})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).pull_request("acme/lib", 7)

    def test_bad_repo_never_calls_the_runner(self):
        run = FakeRun({})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).pull_request("not-a-repo", 7)
        self.assertEqual(run.calls, [])


class ChecksStateTest(unittest.TestCase):
    def state_of(self, payload):
        run = FakeRun({"repos/acme/lib/pulls/7": payload})
        return ghforge.GithubForge(run).pull_request("acme/lib", 7).checks_state

    def test_clean_is_passing(self):
        self.assertEqual(self.state_of(pr_payload(mergeable_state="clean")), "passing")

    def test_unknown_is_pending(self):
        self.assertEqual(self.state_of(pr_payload(mergeable_state="unknown")), "pending")

    def test_unready_states_are_failing(self):
        for raw in ("blocked", "behind", "unstable", "dirty", "draft", "has_hooks"):
            with self.subTest(raw=raw):
                self.assertEqual(self.state_of(pr_payload(mergeable_state=raw)), "failing")

    def test_missing_or_bad_state_is_forge_error(self):
        payload = pr_payload()
        del payload["mergeable_state"]
        bad = [payload]
        for raw in (None, 7, "", "CLEAN", "bogus"):
            bad.append(pr_payload(mergeable_state=raw))
        for payload in bad:
            with self.subTest(payload=payload):
                run = FakeRun({"repos/acme/lib/pulls/7": payload})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).pull_request("acme/lib", 7)


def checks_payload(*statuses):
    """A check-runs answer with one run per status (`queued`, `in_progress`, `completed`)."""
    return {
        "total_count": len(statuses),
        "check_runs": [
            {
                "status": status,
                "conclusion": "success" if status == "completed" else None,
            }
            for status in statuses
        ],
    }


def checks_path(head_sha=HEAD_SHA, repo="acme/lib"):
    return f"repos/{repo}/commits/{head_sha}/check-runs?per_page={ghforge.PER_PAGE}"


class ChecksPendingTest(unittest.TestCase):
    """The forge reports how many checks are still running on the head SHA.

    A separate, optional read: it only decorates a pending checks row
    and never changes the verdict. The read takes one page of up to
    100 runs; a head with more runs reports a lower bound.
    """

    def fetch(self, runs, head_sha=HEAD_SHA, repo="acme/lib"):
        run = FakeRun({checks_path(head_sha, repo): runs})
        return ghforge.GithubForge(run).pending_checks(repo, head_sha), run

    def test_running_check_runs_count_as_pending(self):
        count, run = self.fetch(checks_payload("in_progress", "queued", "completed"))
        self.assertEqual(count, 2)
        self.assertEqual(run.calls, [["api", checks_path()]])

    def test_no_check_runs_is_zero_pending(self):
        count, _ = self.fetch(checks_payload())
        self.assertEqual(count, 0)

    def test_completed_runs_never_count(self):
        count, _ = self.fetch(checks_payload("completed", "completed"))
        self.assertEqual(count, 0)

    def test_one_page_of_runs_is_the_count(self):
        count, run = self.fetch(checks_payload("in_progress", "completed"))
        self.assertEqual(count, 1)
        self.assertIn(f"per_page={ghforge.PER_PAGE}", run.calls[0][1])

    def test_known_in_flight_statuses_count_as_pending(self):
        for status in ("queued", "in_progress", "waiting", "requested", "pending"):
            with self.subTest(status=status):
                count, _ = self.fetch(checks_payload(status, "completed"))
                self.assertEqual(count, 1)

    def test_unknown_run_status_is_forge_error(self):
        for runs in (checks_payload("bogus"), checks_payload("in_progress", "bogus")):
            with self.subTest(runs=runs):
                run = FakeRun({checks_path(): runs})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).pending_checks("acme/lib", HEAD_SHA)

    def test_malformed_check_runs_are_forge_error(self):
        bad = [
            "not json",
            ["a", "list"],
            {},
            {"check_runs": {}},
            {"check_runs": ["queued"]},
            {"check_runs": [{"status": 7}]},
            {"check_runs": [{}]},
            {"total_count": 1},
        ]
        for runs in bad:
            with self.subTest(runs=runs):
                run = FakeRun({checks_path(): runs})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).pending_checks("acme/lib", HEAD_SHA)

    def test_missing_check_runs_read_is_forge_error(self):
        run = FakeRun({})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).pending_checks("acme/lib", HEAD_SHA)

    def test_bad_shapes_never_beyond_validation(self):
        run = FakeRun({})
        adapter = ghforge.GithubForge(run)
        with self.assertRaises(forge.ForgeError):
            adapter.pending_checks("not-a-repo", HEAD_SHA)
        with self.assertRaises(forge.ForgeError):
            adapter.pending_checks("acme/lib", "short")
        self.assertEqual(run.calls, [])

    def test_pull_request_makes_no_check_runs_read(self):
        run = FakeRun({"repos/acme/lib/pulls/7": pr_payload()})
        pr = ghforge.GithubForge(run).pull_request("acme/lib", 7)
        self.assertEqual(pr.checks_pending, 0)
        self.assertEqual(run.calls, [["api", "repos/acme/lib/pulls/7"]])


class MergeShaTest(unittest.TestCase):
    def sha_of(self, payload):
        run = FakeRun({"repos/acme/lib/pulls/7": payload})
        return ghforge.GithubForge(run).pull_request("acme/lib", 7).merge_sha

    def test_open_pr_has_no_merge_sha(self):
        self.assertIsNone(self.sha_of(pr_payload()))

    def test_open_pr_ignores_a_preview_sha(self):
        self.assertIsNone(self.sha_of(pr_payload(merge_commit_sha=MERGE_SHA)))

    def test_closed_unmerged_pr_has_no_merge_sha(self):
        self.assertIsNone(self.sha_of(pr_payload(state="closed")))

    def test_merged_pr_reports_its_merge_sha(self):
        payload = pr_payload(
            state="closed",
            merged=True,
            merged_at="2026-10-01T00:00:00Z",
            merge_commit_sha=MERGE_SHA,
        )
        self.assertEqual(self.sha_of(payload), MERGE_SHA)

    def test_merged_pr_without_a_sha_reads_as_none(self):
        payload = pr_payload(
            state="closed",
            merged=True,
            merged_at="2026-10-01T00:00:00Z",
            merge_commit_sha=None,
        )
        self.assertIsNone(self.sha_of(payload))

    def test_merged_pr_with_a_malformed_sha_is_forge_error(self):
        for raw in ("short", 7):
            with self.subTest(raw=raw):
                payload = pr_payload(
                    state="closed",
                    merged=True,
                    merged_at="2026-10-01T00:00:00Z",
                    merge_commit_sha=raw,
                )
                run = FakeRun({"repos/acme/lib/pulls/7": payload})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).pull_request("acme/lib", 7)


class MergeRun:
    """A scripted `gh` runner for the merge path: GETs in call order, one PUT."""

    def __init__(self, gets, put):
        self.gets = list(gets)
        self.put = put
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        assert args[:1] == ["api"]
        if len(args) > 1 and args[1] == "-X":
            if isinstance(self.put, Exception):
                raise self.put
            assert self.put is not None, "test made no merge call"
            return json.dumps(self.put)
        payload = self.gets.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return json.dumps(payload)


class MergeSeamTest(unittest.TestCase):
    def merged_pr(self, sha=MERGE_SHA):
        return pr_payload(
            state="closed",
            merged=True,
            merged_at="2026-10-01T00:00:00Z",
            merge_commit_sha=sha,
        )

    def commit(self, sha=MERGE_SHA, parents=(BASE_SHA, HEAD_SHA)):
        return {"sha": sha, "parents": [{"sha": parent} for parent in parents]}

    def merge_put(self):
        return {"merged": True, "sha": MERGE_SHA, "message": "Pull Request successfully merged."}

    def test_squash_merge_pins_the_head_and_returns_the_verified_sha(self):
        put = {"merged": True, "sha": MERGE_SHA, "message": "Pull Request successfully merged."}
        run = MergeRun([pr_payload(), self.merged_pr()], put)
        sha = ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(sha, MERGE_SHA)
        self.assertEqual(
            run.calls[1],
            [
                "api",
                "-X",
                "PUT",
                "repos/acme/lib/pulls/7/merge",
                "-f",
                "merge_method=squash",
                "-f",
                f"sha={HEAD_SHA}",
            ],
        )

    def test_merged_at_the_pinned_head_returns_the_sha_without_a_put(self):
        run = MergeRun([self.merged_pr()], None)
        sha = ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(sha, MERGE_SHA)
        self.assertEqual(len(run.calls), 1)

    def test_merged_at_the_pinned_head_merge_commit_checks_the_parents(self):
        run = MergeRun([self.merged_pr(), self.commit()], None)
        sha = ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertEqual(sha, MERGE_SHA)
        self.assertEqual(len(run.calls), 2)
        self.assertEqual(run.calls[1], ["api", f"repos/acme/lib/commits/{MERGE_SHA}"])

    def test_merged_merge_commit_without_the_head_parent_is_unverified(self):
        run = MergeRun([self.merged_pr(), self.commit(parents=(BASE_SHA, OTHER_SHA))], None)
        with self.assertRaises(forge.ForgeError) as ctx:
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)
        self.assertEqual(len(run.calls), 2)

    def test_merged_with_a_moved_head_refuses_without_merging(self):
        payload = self.merged_pr()
        payload["head"]["sha"] = OTHER_SHA
        run = MergeRun([payload], None)
        with self.assertRaises(forge.ForgeRefused):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 1)

    def test_merged_with_no_recorded_sha_refuses_without_merging(self):
        payload = self.merged_pr()
        payload["merge_commit_sha"] = None
        run = MergeRun([payload], None)
        with self.assertRaises(forge.ForgeRefused):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 1)

    def test_closed_pr_refuses_without_merging(self):
        run = MergeRun([pr_payload(state="closed")], None)
        with self.assertRaises(forge.ForgeRefused):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 1)

    def test_moved_head_refuses_without_merging(self):
        payload = pr_payload()
        payload["head"]["sha"] = OTHER_SHA
        run = MergeRun([payload], None)
        with self.assertRaises(forge.ForgeRefused):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 1)

    def test_missing_pr_is_forge_error(self):
        run = MergeRun([RuntimeError("gh exited 1")], None)
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 1)

    def test_unknown_method_is_forge_error_before_any_call(self):
        run = MergeRun([], None)
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="rebase")
        self.assertEqual(run.calls, [])

    def test_bad_shapes_never_call_the_runner(self):
        run = MergeRun([], None)
        adapter = ghforge.GithubForge(run)
        with self.assertRaises(forge.ForgeError):
            adapter.merge("not-a-repo", 7, head_sha=HEAD_SHA, method="squash")
        with self.assertRaises(forge.ForgeError):
            adapter.merge("acme/lib", 7, head_sha="short", method="squash")
        self.assertEqual(run.calls, [])

    def test_runner_failure_during_merge_is_forge_error(self):
        run = MergeRun([pr_payload()], RuntimeError("connection refused"))
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")

    def test_merge_refusal_at_put_is_forge_refused(self):
        for message in (
            "gh: Pull Request is not mergeable (HTTP 405)",
            "gh: Head branch was modified. Review and try the merge again. (HTTP 409)",
        ):
            with self.subTest(message=message):
                run = MergeRun([pr_payload()], RuntimeError(message))
                with self.assertRaises(forge.ForgeRefused):
                    ghforge.GithubForge(run).merge(
                        "acme/lib", 7, head_sha=HEAD_SHA, method="squash"
                    )

    def test_other_put_failures_are_forge_error_not_refused(self):
        for message in (
            "connection refused",
            "gh: Not Found (HTTP 404)",
            "gh: Forbidden (HTTP 403)",
            "gh: Validation Failed (HTTP 422)",
            "failed to connect to 127.0.0.1 port 4050: Connection refused",
        ):
            with self.subTest(message=message):
                run = MergeRun([pr_payload()], RuntimeError(message))
                with self.assertRaises(forge.ForgeError) as ctx:
                    ghforge.GithubForge(run).merge(
                        "acme/lib", 7, head_sha=HEAD_SHA, method="squash"
                    )
                self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)

    def test_unaccepted_merge_answer_is_forge_error(self):
        for put in ({"merged": False, "sha": MERGE_SHA}, {"merged": True, "sha": "short"}):
            with self.subTest(put=put):
                run = MergeRun([pr_payload()], put)
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).merge(
                        "acme/lib", 7, head_sha=HEAD_SHA, method="squash"
                    )

    def test_verify_mismatch_fails_closed(self):
        put = {"merged": True, "sha": MERGE_SHA, "message": "Pull Request successfully merged."}
        cases = [pr_payload(), self.merged_pr(sha=OTHER_SHA)]
        for verify in cases:
            with self.subTest(verify=verify):
                run = MergeRun([pr_payload(), verify], put)
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).merge(
                        "acme/lib", 7, head_sha=HEAD_SHA, method="squash"
                    )

    def test_merge_commit_sends_the_method_and_checks_the_parents(self):
        run = MergeRun(
            [pr_payload(), self.merged_pr(), self.commit()],
            self.merge_put(),
        )
        sha = ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertEqual(sha, MERGE_SHA)
        self.assertEqual(
            run.calls[1],
            [
                "api",
                "-X",
                "PUT",
                "repos/acme/lib/pulls/7/merge",
                "-f",
                "merge_method=merge",
                "-f",
                f"sha={HEAD_SHA}",
            ],
        )
        self.assertEqual(run.calls[3], ["api", f"repos/acme/lib/commits/{MERGE_SHA}"])

    def test_squash_merge_never_reads_the_merge_commit(self):
        run = MergeRun([pr_payload(), self.merged_pr()], self.merge_put())
        ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(len(run.calls), 3)

    def test_merge_commit_without_the_head_parent_is_unverified(self):
        run = MergeRun(
            [
                pr_payload(),
                self.merged_pr(),
                self.commit(parents=(BASE_SHA, OTHER_SHA)),
            ],
            self.merge_put(),
        )
        with self.assertRaises(forge.ForgeError) as ctx:
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)
        self.assertEqual(len(run.calls), 4)

    def test_merge_commit_malformed_commit_is_forge_error(self):
        bad = [
            ["a", "list"],
            {},
            {"sha": MERGE_SHA},
            {"sha": MERGE_SHA, "parents": {}},
            {"sha": MERGE_SHA, "parents": ["b" * 40]},
            {"sha": MERGE_SHA, "parents": [{"sha": "short"}]},
            {"sha": MERGE_SHA, "parents": [{"sha": 7}]},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                run = MergeRun(
                    [pr_payload(), self.merged_pr(), payload],
                    self.merge_put(),
                )
                with self.assertRaises(forge.ForgeError) as ctx:
                    ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
                self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)
                self.assertEqual(len(run.calls), 4)

    def test_merge_commit_fetch_failure_is_forge_error(self):
        run = MergeRun(
            [
                pr_payload(),
                self.merged_pr(),
                RuntimeError("connection refused"),
            ],
            self.merge_put(),
        )
        with self.assertRaises(forge.ForgeError) as ctx:
            ghforge.GithubForge(run).merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)
        self.assertEqual(len(run.calls), 4)


class FakeForgeMergeTest(unittest.TestCase):
    def test_merge_stamps_merged_with_the_merge_sha(self):
        fake = FakeForge(pulls=[make_pr()])
        sha = fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")
        self.assertEqual(sha, MERGE_SHA)
        pr = fake.pull_request("acme/lib", 7)
        self.assertEqual(pr.state, forge.MERGED)
        self.assertEqual(pr.merge_sha, MERGE_SHA)

    def test_merge_refuses_a_closed_pr(self):
        fake = FakeForge(pulls=[make_pr(state="closed")])
        with self.assertRaises(forge.ForgeRefused):
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")

    def test_merge_of_a_merged_pr_at_the_pin_returns_its_sha(self):
        fake = FakeForge(pulls=[make_pr(state="merged", merge_sha=MERGE_SHA)])
        self.assertEqual(fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash"), MERGE_SHA)

    def test_merge_of_a_merged_pr_with_no_sha_refuses(self):
        fake = FakeForge(pulls=[make_pr(state="merged", merge_sha=None)])
        with self.assertRaises(forge.ForgeRefused):
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")

    def test_merge_refuses_a_moved_head(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeRefused):
            fake.merge("acme/lib", 7, head_sha=OTHER_SHA, method="squash")

    def test_merge_refuses_an_unknown_method(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeError):
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="rebase")

    def test_merge_commit_method_stamps_merged_with_the_merge_sha(self):
        fake = FakeForge(pulls=[make_pr()])
        sha = fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertEqual(sha, MERGE_SHA)
        pr = fake.pull_request("acme/lib", 7)
        self.assertEqual(pr.state, forge.MERGED)
        self.assertEqual(pr.merge_sha, MERGE_SHA)

    def test_merge_commit_method_records_parents_covering_the_head(self):
        fake = FakeForge(pulls=[make_pr()])
        fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertIn(HEAD_SHA, fake.commits[MERGE_SHA])

    def test_merge_commit_method_rechecks_the_parents_at_the_pin(self):
        fake = FakeForge(pulls=[make_pr()])
        fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertEqual(fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge"), MERGE_SHA)

    def test_merged_at_the_pin_with_staged_parents_returns_the_sha(self):
        fake = FakeForge(
            pulls=[make_pr(state="merged", merge_sha=MERGE_SHA)],
            commits={MERGE_SHA: (BASE_SHA, HEAD_SHA)},
        )
        self.assertEqual(fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge"), MERGE_SHA)

    def test_merged_at_the_pin_with_no_recorded_parents_is_unverified(self):
        fake = FakeForge(pulls=[make_pr(state="merged", merge_sha=MERGE_SHA)])
        with self.assertRaises(forge.ForgeError) as ctx:
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)

    def test_merged_at_the_pin_without_the_head_parent_is_unverified(self):
        fake = FakeForge(
            pulls=[make_pr(state="merged", merge_sha=MERGE_SHA)],
            commits={MERGE_SHA: (BASE_SHA, OTHER_SHA)},
        )
        with self.assertRaises(forge.ForgeError) as ctx:
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="merge")
        self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)

    def test_merge_of_a_missing_pr_is_forge_error(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeError):
            fake.merge("acme/lib", 9, head_sha=HEAD_SHA, method="squash")

    def test_merge_rejects_bad_shapes_like_the_adapter(self):
        fake = FakeForge(pulls=[make_pr()])
        for repo, head in (("not-a-repo", HEAD_SHA), ("acme/lib", "short")):
            with self.subTest(repo=repo, head=head):
                with self.assertRaises(forge.ForgeError) as ctx:
                    fake.merge(repo, 7, head_sha=head, method="squash")
                self.assertNotIsInstance(ctx.exception, forge.ForgeRefused)

    def test_fail_names_raise_forge_error(self):
        fake = FakeForge(pulls=[make_pr()], fail={"merge"})
        with self.assertRaises(forge.ForgeError):
            fake.merge("acme/lib", 7, head_sha=HEAD_SHA, method="squash")

    def test_each_checks_state_round_trips(self):
        pulls = [
            make_pr(number=n, checks_state=state)
            for n, state in enumerate(("passing", "pending", "failing"), start=1)
        ]
        fake = FakeForge(pulls=pulls)
        for number, state in ((1, "passing"), (2, "pending"), (3, "failing")):
            with self.subTest(state=state):
                self.assertEqual(fake.pull_request("acme/lib", number).checks_state, state)


class ForgeRefusedTest(unittest.TestCase):
    def test_exit_code_is_gate_said_no(self):
        self.assertEqual(forge.ForgeRefused("no").exit_code, 1)
        self.assertIsInstance(forge.ForgeRefused("no"), forge.ForgeError)


class PrIndexTest(unittest.TestCase):
    def index_pr(self, ref, state="open", merged_at=None, merged=False, number=1):
        payload = pr_payload(number=number, state=state)
        payload["head"] = {"ref": ref, "sha": HEAD_SHA, "repo": {"full_name": "acme/lib"}}
        payload["merged_at"] = merged_at
        payload["merged"] = merged
        return payload

    def test_single_short_page(self):
        responses = {
            "repos/acme/lib/pulls?state=all&per_page=100&page=1": [
                self.index_pr("feat/1-a"),
                self.index_pr("feat/2-b", state="closed"),
                self.index_pr("feat/3-c", state="closed", merged_at="2026-10-01T00:00:00Z"),
            ]
        }
        index = ghforge.GithubForge(FakeRun(responses)).pr_index("acme/lib")
        self.assertEqual(index, {"feat/1-a": "open", "feat/2-b": "closed", "feat/3-c": "merged"})

    def test_pagination_follows_full_pages(self):
        with mock.patch.object(ghforge, "PER_PAGE", 2):
            first = [self.index_pr("feat/1-a", number=1), self.index_pr("feat/2-b", number=2)]
            second = [self.index_pr("feat/3-c", number=3)]
            responses = {
                "repos/acme/lib/pulls?state=all&per_page=2&page=1": first,
                "repos/acme/lib/pulls?state=all&per_page=2&page=2": second,
            }
            run = FakeRun(responses)
            index = ghforge.GithubForge(run).pr_index("acme/lib")
        self.assertEqual(index, {"feat/1-a": "open", "feat/2-b": "open", "feat/3-c": "open"})
        self.assertEqual(
            [c[1] for c in run.calls],
            [
                "repos/acme/lib/pulls?state=all&per_page=2&page=1",
                "repos/acme/lib/pulls?state=all&per_page=2&page=2",
            ],
        )

    def test_rest_api_only(self):
        responses = {"repos/acme/lib/pulls?state=all&per_page=100&page=1": []}
        run = FakeRun(responses)
        ghforge.GithubForge(run).pr_index("acme/lib")
        for call in run.calls:
            self.assertNotIn("graphql", call)

    def test_non_list_page_is_forge_error(self):
        responses = {"repos/acme/lib/pulls?state=all&per_page=100&page=1": {"number": 7}}
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(FakeRun(responses)).pr_index("acme/lib")

    def test_malformed_entry_is_forge_error(self):
        responses = {"repos/acme/lib/pulls?state=all&per_page=100&page=1": [{"state": "open"}]}
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(FakeRun(responses)).pr_index("acme/lib")

    def test_runner_failure_is_forge_error(self):
        responses = {"repos/acme/lib/pulls?state=all&per_page=100&page=1": RuntimeError("boom")}
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(FakeRun(responses)).pr_index("acme/lib")


class ForgeErrorTest(unittest.TestCase):
    def test_exit_code_is_unreachable(self):
        self.assertEqual(forge.ForgeError("x").exit_code, 3)
        self.assertIsInstance(forge.ForgeError("x"), Exception)


class FakeForgeTest(unittest.TestCase):
    def test_missing_pr_fails_closed(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeError):
            fake.pull_request("acme/lib", 999)
        self.assertEqual(fake.pull_request("acme/lib", 7), make_pr())

    def test_index_round_trips(self):
        fake = FakeForge(index={"feat/7-x": "merged"})
        self.assertEqual(fake.pr_index("acme/lib"), {"feat/7-x": "merged"})


class CmdRun:
    """A fake `gh` runner keyed by the full argv tuple."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        answer = self.responses[tuple(args)]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps(answer)


class CurrentUserTest(unittest.TestCase):
    def test_login_round_trips(self):
        run = CmdRun({("api", "user"): {"login": "operator"}})
        self.assertEqual(ghforge.GithubForge(run).current_user(), "operator")
        self.assertEqual(run.calls, [["api", "user"]])

    def test_missing_login_is_forge_error(self):
        for payload in ({"login": ""}, {}, {"login": 7}, ["operator"]):
            with self.subTest(payload=payload):
                run = CmdRun({("api", "user"): payload})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).current_user()

    def test_runner_failure_is_forge_error(self):
        run = CmdRun({("api", "user"): RuntimeError("boom")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).current_user()


class RepoExistsTest(unittest.TestCase):
    def test_present_repo_is_true(self):
        run = CmdRun({("api", "repos/acme/lib"): {"full_name": "acme/lib"}})
        self.assertTrue(ghforge.GithubForge(run).repo_exists("acme/lib"))

    def test_missing_repo_is_false(self):
        run = CmdRun({("api", "repos/acme/missing"): RuntimeError("gh: Not Found (HTTP 404)")})
        self.assertFalse(ghforge.GithubForge(run).repo_exists("acme/missing"))

    def test_port_number_is_not_a_missing_repo(self):
        run = CmdRun(
            {
                ("api", "repos/acme/lib"): RuntimeError(
                    "failed to connect to 127.0.0.1 port 4040: Connection refused"
                )
            }
        )
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_exists("acme/lib")

    def test_unauthorized_is_unreachable(self):
        for message in (
            "gh: Bad credentials (HTTP 401)",
            "gh: Resource not accessible by personal access token (HTTP 403)",
        ):
            with self.subTest(message=message):
                run = CmdRun({("api", "repos/acme/lib"): RuntimeError(message)})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).repo_exists("acme/lib")

    def test_unreachable_is_forge_error(self):
        run = CmdRun({("api", "repos/acme/lib"): RuntimeError("connection refused")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_exists("acme/lib")

    def test_bad_name_never_calls_the_runner(self):
        run = CmdRun({})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_exists("not-a-repo")
        self.assertEqual(run.calls, [])


class CreateRepoTest(unittest.TestCase):
    URL = "https://github.com/acme/lib.git"

    def test_private_create_runs_the_exact_argv_and_returns_the_url(self):
        run = CmdRun(
            {
                ("repo", "create", "acme/lib", "--private"): "",
                ("api", "repos/acme/lib"): {"clone_url": self.URL},
            }
        )
        url = ghforge.GithubForge(run).create_repo("acme", "lib")
        self.assertEqual(url, self.URL)
        self.assertEqual(
            run.calls,
            [["repo", "create", "acme/lib", "--private"], ["api", "repos/acme/lib"]],
        )

    def test_public_create_passes_public(self):
        run = CmdRun(
            {
                ("repo", "create", "acme/lib", "--public"): "",
                ("api", "repos/acme/lib"): {"clone_url": self.URL},
            }
        )
        url = ghforge.GithubForge(run).create_repo("acme", "lib", private=False)
        self.assertEqual(url, self.URL)

    def test_already_exists_is_forge_exists(self):
        run = CmdRun(
            {("repo", "create", "acme/lib", "--private"): RuntimeError("Name already exists")}
        )
        with self.assertRaises(forge.ForgeExists):
            ghforge.GithubForge(run).create_repo("acme", "lib")

    def test_unreachable_is_forge_error(self):
        run = CmdRun(
            {("repo", "create", "acme/lib", "--private"): RuntimeError("connection refused")}
        )
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).create_repo("acme", "lib")

    def test_unusable_answer_is_forge_error(self):
        run = CmdRun(
            {
                ("repo", "create", "acme/lib", "--private"): "",
                ("api", "repos/acme/lib"): {"clone_url": ""},
            }
        )
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).create_repo("acme", "lib")

    def test_bad_shapes_never_call_the_runner(self):
        run = CmdRun({})
        adapter = ghforge.GithubForge(run)
        for owner, name in (
            ("", "lib"),
            ("ac me", "lib"),
            ("acme", "li/b"),
            ("acme", "lib.git"),
            ("acme", "-lib"),
            ("acme", ".lib"),
            ("acme", "li:b"),
            ("acme", "lïb"),
            ("acme", ""),
            ("acme", "-"),
        ):
            with self.subTest(owner=owner, name=name):
                with self.assertRaises(forge.ForgeError):
                    adapter.create_repo(owner, name)
        self.assertEqual(run.calls, [])


class RepoEmptyTest(unittest.TestCase):
    def test_no_branches_is_empty(self):
        run = CmdRun(
            {
                ("api", "repos/acme/lib/branches"): [],
                ("api", "repos/acme/lib/tags"): [],
            }
        )
        self.assertTrue(ghforge.GithubForge(run).repo_empty("acme/lib"))

    def test_a_branch_is_not_empty(self):
        run = CmdRun(
            {
                ("api", "repos/acme/lib/branches"): [{"name": "main"}],
                ("api", "repos/acme/lib/tags"): [],
            }
        )
        self.assertFalse(ghforge.GithubForge(run).repo_empty("acme/lib"))

    def test_a_surviving_tag_is_not_empty(self):
        run = CmdRun(
            {
                ("api", "repos/acme/lib/branches"): [],
                ("api", "repos/acme/lib/tags"): [{"name": "v0.1"}],
            }
        )
        self.assertFalse(ghforge.GithubForge(run).repo_empty("acme/lib"))

    def test_malformed_answer_is_forge_error(self):
        run = CmdRun(
            {
                ("api", "repos/acme/lib/branches"): {"name": "main"},
                ("api", "repos/acme/lib/tags"): [],
            }
        )
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_empty("acme/lib")

    def test_runner_failure_is_forge_error(self):
        run = CmdRun({("api", "repos/acme/lib/branches"): RuntimeError("boom")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_empty("acme/lib")

    def test_bad_name_never_calls_the_runner(self):
        run = CmdRun({})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).repo_empty("not-a-repo")
        self.assertEqual(run.calls, [])


class CloneUrlTest(unittest.TestCase):
    URL = "https://github.com/acme/lib.git"

    def test_url_round_trips(self):
        run = CmdRun({("api", "repos/acme/lib"): {"clone_url": self.URL}})
        self.assertEqual(ghforge.GithubForge(run).clone_url("acme/lib"), self.URL)

    def test_missing_url_is_forge_error(self):
        run = CmdRun({("api", "repos/acme/lib"): {"full_name": "acme/lib"}})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).clone_url("acme/lib")

    def test_runner_failure_is_forge_error(self):
        run = CmdRun({("api", "repos/acme/lib"): RuntimeError("boom")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).clone_url("acme/lib")


class DescribeCreateTest(unittest.TestCase):
    def test_private_is_the_default(self):
        self.assertEqual(
            ghforge.GithubForge(CmdRun({})).describe_create("lib", "acme"),
            "gh repo create acme/lib --private",
        )

    def test_public_and_missing_owner(self):
        adapter = ghforge.GithubForge(CmdRun({}))
        self.assertEqual(
            adapter.describe_create("lib", "acme", private=False),
            "gh repo create acme/lib --public",
        )
        self.assertEqual(adapter.describe_create("lib"), "gh repo create lib --private")

    def test_bad_shapes_are_forge_error(self):
        adapter = ghforge.GithubForge(CmdRun({}))
        for name, owner in (("", "acme"), ("li/b", "acme"), ("lib.git", "acme"), ("lib", "ac me")):
            with self.subTest(name=name, owner=owner):
                with self.assertRaises(forge.ForgeError):
                    adapter.describe_create(name, owner)

    def test_describe_is_pure(self):
        run = CmdRun({})
        ghforge.GithubForge(run).describe_create("lib", "acme")
        self.assertEqual(run.calls, [])


class ForgeExistsTest(unittest.TestCase):
    def test_exit_code_is_race_lost(self):
        self.assertEqual(forge.ForgeExists("taken").exit_code, 2)
        self.assertIsInstance(forge.ForgeExists("taken"), forge.ForgeError)


class FakeForgeRemoteTest(unittest.TestCase):
    def empty_repo(self):
        return {"private": True, "empty": True, "url": "https://example.com/acme/lib.git"}

    def test_round_trip(self):
        fake = FakeForge(user="operator", repos={"acme/lib": self.empty_repo()})
        self.assertEqual(fake.current_user(), "operator")
        self.assertTrue(fake.repo_exists("acme/lib"))
        self.assertFalse(fake.repo_exists("acme/other"))
        self.assertTrue(fake.repo_empty("acme/lib"))
        self.assertEqual(fake.clone_url("acme/lib"), "https://example.com/acme/lib.git")
        self.assertEqual(fake.describe_create("lib", "acme"), "gh repo create acme/lib --private")

    def test_create_records_visibility(self):
        fake = FakeForge(user="operator")
        url = fake.create_repo("acme", "lib", private=False)
        self.assertEqual(url, "https://example.com/acme/lib.git")
        self.assertEqual(fake.created, [("acme", "lib", False)])
        self.assertFalse(fake.repos["acme/lib"]["private"])
        self.assertTrue(fake.repo_empty("acme/lib"))

    def test_create_on_an_existing_repo_raises_exists(self):
        fake = FakeForge(user="operator", repos={"acme/lib": self.empty_repo()})
        with self.assertRaises(forge.ForgeExists):
            fake.create_repo("acme", "lib")

    def test_race_repo_raises_exists_despite_a_negative_precheck(self):
        fake = FakeForge(user="operator", race={"acme/lib"})
        self.assertFalse(fake.repo_exists("acme/lib"))
        with self.assertRaises(forge.ForgeExists):
            fake.create_repo("acme", "lib")

    def test_fail_names_raise_forge_error(self):
        fake = FakeForge(user="operator", fail={"current_user", "repo_exists"})
        with self.assertRaises(forge.ForgeError):
            fake.current_user()
        with self.assertRaises(forge.ForgeError):
            fake.repo_exists("acme/lib")

    def test_user_exception_is_raised(self):
        fake = FakeForge(user=forge.ForgeError("down"))
        with self.assertRaises(forge.ForgeError):
            fake.current_user()


class RemoteUrlTest(unittest.TestCase):
    def test_scp_like(self):
        self.assertEqual(ghforge.repo_from_remote_url("git@github.com:acme/lib.git"), "acme/lib")

    def test_https(self):
        self.assertEqual(
            ghforge.repo_from_remote_url("https://github.com/acme/lib.git"), "acme/lib"
        )
        self.assertEqual(ghforge.repo_from_remote_url("https://github.com/acme/lib"), "acme/lib")
        self.assertEqual(ghforge.repo_from_remote_url("https://github.com/acme/lib/"), "acme/lib")

    def test_ssh_and_git_schemes(self):
        self.assertEqual(
            ghforge.repo_from_remote_url("ssh://git@github.com/acme/lib.git"), "acme/lib"
        )
        self.assertEqual(ghforge.repo_from_remote_url("git://github.com/acme/lib.git"), "acme/lib")

    def test_non_github_remote_is_none(self):
        self.assertIsNone(ghforge.repo_from_remote_url("git@example.com:acme/lib.git"))
        self.assertIsNone(ghforge.repo_from_remote_url("https://example.com/acme/lib.git"))
        self.assertIsNone(ghforge.repo_from_remote_url("/srv/clones/lib"))
        self.assertIsNone(ghforge.repo_from_remote_url(""))
        self.assertIsNone(ghforge.repo_from_remote_url(None))

    def test_bad_paths_are_none(self):
        self.assertIsNone(ghforge.repo_from_remote_url("https://github.com/acme"))
        self.assertIsNone(ghforge.repo_from_remote_url("https://github.com/a/b/c"))
        self.assertIsNone(ghforge.repo_from_remote_url("git@github.com:acme/lib/.git"))


class OriginRepoTest(unittest.TestCase):
    def git(self, stdout="", returncode=0, fail=False):
        def run(args, cwd):
            self.assertEqual(args, ["remote", "get-url", "origin"])
            if fail:
                raise OSError("no git")
            return mock.Mock(returncode=returncode, stdout=stdout)

        return run

    def test_origin_url(self):
        run = self.git("git@github.com:acme/lib.git\n")
        self.assertEqual(ghforge.origin_repo("/clone", run), "acme/lib")

    def test_no_origin_is_none(self):
        run = self.git(stdout="", returncode=1)
        self.assertIsNone(ghforge.origin_repo("/clone", run))

    def test_git_failure_is_none(self):
        self.assertIsNone(ghforge.origin_repo("/clone", self.git(fail=True)))

    def test_non_github_origin_is_none(self):
        self.assertIsNone(ghforge.origin_repo("/clone", self.git("/srv/clones/lib\n")))


class RepoNameHelper(unittest.TestCase):
    def test_the_cli_and_adapter_share_one_definition(self):
        from korapy import reviewcli

        self.assertFalse(hasattr(reviewcli, "_FORGE_REPO"))
        for good in ("acme/lib", "a-b/c.d"):
            self.assertTrue(ghforge.is_repo_name(good))
        for bad in ("lib", "a/b/c", "a b/c", "", None, 7):
            self.assertFalse(ghforge.is_repo_name(bad))


class PullRequestBodyTest(unittest.TestCase):
    def test_body_defaults_to_empty(self):
        self.assertEqual(make_pr().body, "")

    def test_body_round_trips(self):
        payload = pr_payload()
        payload["body"] = "Closes #7\n\nSome text."
        run = FakeRun({"repos/acme/lib/pulls/7": payload})
        pr = ghforge.GithubForge(run).pull_request("acme/lib", 7)
        self.assertEqual(pr.body, "Closes #7\n\nSome text.")

    def test_missing_or_null_body_reads_as_empty(self):
        for payload in (pr_payload(), {**pr_payload(), "body": None}):
            with self.subTest(payload=payload.get("body")):
                run = FakeRun({"repos/acme/lib/pulls/7": payload})
                pr = ghforge.GithubForge(run).pull_request("acme/lib", 7)
                self.assertEqual(pr.body, "")

    def test_non_string_body_is_forge_error(self):
        payload = pr_payload()
        payload["body"] = 7
        run = FakeRun({"repos/acme/lib/pulls/7": payload})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).pull_request("acme/lib", 7)


def files_payload(*names):
    return [{"filename": name, "status": "modified"} for name in names]


def files_path(repo="acme/lib", number=7, page=1, per_page=None):
    from korapy.github import forge as ghforge_mod

    width = per_page if per_page is not None else ghforge_mod.PER_PAGE
    return f"repos/{repo}/pulls/{number}/files?per_page={width}&page={page}"


class ChangedFilesTest(unittest.TestCase):
    def test_single_short_page(self):
        responses = {files_path(): files_payload("src/korapy/merge.py", "tests/test_merge.py")}
        run = FakeRun(responses)
        self.assertEqual(
            ghforge.GithubForge(run).changed_files("acme/lib", 7),
            ("src/korapy/merge.py", "tests/test_merge.py"),
        )
        self.assertEqual(run.calls, [["api", files_path()]])

    def test_pagination_follows_full_pages(self):
        with mock.patch.object(ghforge, "PER_PAGE", 2):
            responses = {
                files_path(per_page=2, page=1): files_payload("a.py", "b.py"),
                files_path(per_page=2, page=2): files_payload("c.py"),
            }
            run = FakeRun(responses)
            self.assertEqual(
                ghforge.GithubForge(run).changed_files("acme/lib", 7), ("a.py", "b.py", "c.py")
            )
        self.assertEqual(
            [c[1] for c in run.calls],
            [files_path(per_page=2, page=1), files_path(per_page=2, page=2)],
        )

    def test_empty_listing_is_empty(self):
        run = FakeRun({files_path(): []})
        self.assertEqual(ghforge.GithubForge(run).changed_files("acme/lib", 7), ())

    def test_malformed_pages_are_forge_error(self):
        bad = [
            {"files": []},
            [{"status": "modified"}],
            [{"filename": 7}],
            [{"filename": ""}],
            "not json",
        ]
        for page in bad:
            with self.subTest(page=page):
                run = FakeRun({files_path(): page})
                with self.assertRaises(forge.ForgeError):
                    ghforge.GithubForge(run).changed_files("acme/lib", 7)

    def test_runner_failure_is_forge_error(self):
        run = FakeRun({files_path(): RuntimeError("boom")})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).changed_files("acme/lib", 7)

    def test_bad_repo_never_calls_the_runner(self):
        run = FakeRun({})
        with self.assertRaises(forge.ForgeError):
            ghforge.GithubForge(run).changed_files("not-a-repo", 7)
        self.assertEqual(run.calls, [])


def threads_data(*, resolved=0, unresolved=0, unknown=0, decision=None, truncated=False):
    nodes: list = [{"isResolved": True}] * resolved
    nodes += [{"isResolved": False}] * unresolved
    nodes += [{"isResolved": "bogus"}] * unknown
    return {
        "repository": {
            "pullRequest": {
                "reviewDecision": decision,
                "reviewThreads": {
                    "nodes": nodes,
                    "pageInfo": {"hasNextPage": truncated},
                },
            }
        }
    }


class GraphqlRun:
    """A fake raw `gh` runner for one GraphQL read, recording its calls."""

    def __init__(self, payload_or_error):
        self.payload_or_error = payload_or_error
        self.calls: list = []

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        if isinstance(self.payload_or_error, Exception):
            raise self.payload_or_error
        return json.dumps({"data": self.payload_or_error})


class ReviewThreadsTest(unittest.TestCase):
    def adapter(self, payload_or_error):
        from tests.test_board_fields import FakePacer

        run = GraphqlRun(payload_or_error)
        return ghforge.GithubForge(run, pacer=FakePacer(), graphql_run=run), run

    def test_clear_threads_with_an_approval(self):
        adapter, run = self.adapter(threads_data(decision="APPROVED"))
        threads = adapter.review_threads("acme/lib", 7)
        self.assertEqual(threads.unresolved, 0)
        self.assertEqual(threads.unknown, 0)
        self.assertFalse(threads.change_requested)
        self.assertEqual(len(run.calls), 1)
        flat = " ".join(run.calls[0])
        self.assertIn("graphql", flat)
        self.assertIn("reviewThreads", flat)
        self.assertIn("reviewDecision", flat)

    def test_unresolved_threads_count(self):
        adapter, _ = self.adapter(threads_data(resolved=2, unresolved=3, decision="APPROVED"))
        threads = adapter.review_threads("acme/lib", 7)
        self.assertEqual((threads.unresolved, threads.unknown), (3, 0))

    def test_unreadable_thread_states_count_as_unknown(self):
        adapter, _ = self.adapter(threads_data(resolved=1, unknown=2, decision="APPROVED"))
        threads = adapter.review_threads("acme/lib", 7)
        self.assertEqual((threads.unresolved, threads.unknown), (0, 2))

    def test_truncated_listing_counts_as_unknown(self):
        adapter, _ = self.adapter(threads_data(decision="APPROVED", truncated=True))
        threads = adapter.review_threads("acme/lib", 7)
        self.assertEqual(threads.unknown, 1)

    def test_change_requested_decision(self):
        adapter, _ = self.adapter(threads_data(decision="CHANGES_REQUESTED"))
        self.assertTrue(adapter.review_threads("acme/lib", 7).change_requested)

    def test_quiet_decisions_are_not_change_requests(self):
        for decision in ("APPROVED", "REVIEW_REQUIRED", None):
            with self.subTest(decision=decision):
                adapter, _ = self.adapter(threads_data(decision=decision))
                self.assertFalse(adapter.review_threads("acme/lib", 7).change_requested)

    def test_unrecognized_decision_is_unknown(self):
        adapter, _ = self.adapter(threads_data(decision="BOGUS"))
        self.assertIsNone(adapter.review_threads("acme/lib", 7).change_requested)

    def test_missing_pr_is_forge_error(self):
        adapter, _ = self.adapter({"repository": {"pullRequest": None}})
        with self.assertRaises(forge.ForgeError):
            adapter.review_threads("acme/lib", 7)

    def test_malformed_answers_are_forge_error(self):
        bad = [
            {"repository": {}},
            {"repository": {"pullRequest": {"reviewDecision": "APPROVED"}}},
            {"repository": {"pullRequest": ["not", "a", "dict"]}},
        ]
        for data in bad:
            with self.subTest(data=data):
                adapter, _ = self.adapter(data)
                with self.assertRaises(forge.ForgeError):
                    adapter.review_threads("acme/lib", 7)

    def test_malformed_thread_list_is_forge_error(self):
        data = threads_data(decision="APPROVED")
        data["repository"]["pullRequest"]["reviewThreads"]["nodes"] = {"isResolved": True}
        adapter, _ = self.adapter(data)
        with self.assertRaises(forge.ForgeError):
            adapter.review_threads("acme/lib", 7)

    def test_runner_failure_is_forge_error(self):
        adapter, _ = self.adapter(RuntimeError("boom"))
        with self.assertRaises(forge.ForgeError):
            adapter.review_threads("acme/lib", 7)

    def test_rate_limit_retries_after_the_reported_reset(self):
        from korapy.github import gh
        from tests.test_board_fields import FakePacer

        data = threads_data(decision="APPROVED")
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if list(args) == ["api", "rate_limit"]:
                return json.dumps({"resources": {"core": {"reset": 0}, "graphql": {"reset": 1000}}})
            if len([c for c in calls if c != ["api", "rate_limit"]]) == 1:
                raise gh.GhError("unavailable", "GraphQL: API rate limit exceeded")
            return json.dumps({"data": data})

        pacer = FakePacer()
        adapter = ghforge.GithubForge(fake_run, pacer=pacer, graphql_run=fake_run)
        threads = adapter.review_threads("acme/lib", 7)
        # The GraphQL reset already passed, so the retry ran at once.
        self.assertFalse(threads.change_requested)
        self.assertEqual(len([c for c in calls if c != ["api", "rate_limit"]]), 2)
        self.assertIn(["api", "rate_limit"], calls)
        self.assertEqual(pacer.cooldowns, [])

    def test_unreadable_reset_gives_up_as_forge_error(self):
        from korapy.github import gh
        from tests.test_board_fields import FakePacer

        def fake_run(args, **kwargs):
            if list(args) == ["api", "rate_limit"]:
                raise RuntimeError("no route for rate_limit")
            raise gh.GhError("unavailable", "GraphQL: API rate limit exceeded")

        adapter = ghforge.GithubForge(fake_run, pacer=FakePacer(), graphql_run=fake_run)
        with self.assertRaises(forge.ForgeError) as caught:
            adapter.review_threads("acme/lib", 7)
        self.assertIn("giving up after", str(caught.exception))

    def test_bad_repo_never_calls_the_runner(self):
        adapter, run = self.adapter(threads_data(decision="APPROVED"))
        with self.assertRaises(forge.ForgeError):
            adapter.review_threads("not-a-repo", 7)
        self.assertEqual(run.calls, [])

    def test_review_threads_tags_the_forge_caller(self):
        from tests.test_board_fields import FakePacer

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return threads_data(decision="APPROVED")

        run = GraphqlRun(threads_data(decision="APPROVED"))
        adapter = ghforge.GithubForge(run, pacer=FakePacer(), graphql_run=run, caller="merge")
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            threads = adapter.review_threads("acme/lib", 7)
        self.assertFalse(threads.change_requested)
        self.assertEqual(seen.get("caller"), "merge")

    def test_review_threads_defaults_to_the_drive_caller(self):
        from tests.test_board_fields import FakePacer

        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return threads_data(decision="APPROVED")

        run = GraphqlRun(threads_data(decision="APPROVED"))
        adapter = ghforge.GithubForge(run, pacer=FakePacer(), graphql_run=run)
        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            adapter.review_threads("acme/lib", 7)
        self.assertEqual(seen.get("caller"), "drive")


class VerbForgeCallerTagTest(unittest.TestCase):
    """Every verb's production forge tags its review-threads read.

    The merge gate's GraphQL read must land on the verb's own call-log
    tag (not the drive default), so `gh-calls` attributes each verb's
    evaluation apart from loop reads.
    """

    def threads_caller(self, forge_adapter):
        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return threads_data(decision="APPROVED")

        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            threads = forge_adapter.review_threads("acme/lib", 7)
        self.assertFalse(threads.change_requested)
        return seen.get("caller")

    def test_merge_forge_tags_merge(self):
        from korapy import mergecli

        self.assertEqual(self.threads_caller(mergecli._production_forge()), "merge")

    def test_gc_forge_tags_gc(self):
        from korapy import gccli

        self.assertEqual(self.threads_caller(gccli._production_forge()), "gc")

    def test_review_forge_tags_review(self):
        from korapy import reviewcli

        self.assertEqual(self.threads_caller(reviewcli._production_forge()), "review")

    def test_new_forge_tags_new(self):
        from korapy import new

        self.assertEqual(self.threads_caller(new._production_forge()), "new")

    def test_github_forge_tags_github(self):
        from korapy import trackers

        self.assertEqual(self.threads_caller(trackers.production_forge()), "github")

    def test_drive_forge_tags_drive_merge(self):
        from korapy import drivehub

        self.assertEqual(self.threads_caller(drivehub.in_pass_forge()), "drive-merge")


class ReviewThreadsPriorityTest(unittest.TestCase):
    """The merge gate's GraphQL read draws the forge's bucket class.

    Loop forges stop at the reserve; agent and forge-action forges
    spend it, so a ready merge never defers a pass for want of a
    review-threads read. The default stays loop; every verb and
    in-pass forge below spends the agent share.
    """

    def threads_priority(self, forge_adapter):
        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return threads_data(decision="APPROVED")

        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            threads = forge_adapter.review_threads("acme/lib", 7)
        self.assertFalse(threads.change_requested)
        return seen.get("priority")

    def test_default_forge_reads_on_the_loop_share(self):
        from tests.test_board_fields import FakePacer

        run = GraphqlRun(threads_data(decision="APPROVED"))
        adapter = ghforge.GithubForge(run, pacer=FakePacer(), graphql_run=run)
        self.assertEqual(self.threads_priority(adapter), gh.LOOP_PRIORITY)

    def test_agent_forge_read_spends_the_reserve(self):
        from tests.test_board_fields import FakePacer

        run = GraphqlRun(threads_data(decision="APPROVED"))
        adapter = ghforge.GithubForge(
            run, pacer=FakePacer(), graphql_run=run, priority=gh.AGENT_PRIORITY
        )
        self.assertEqual(self.threads_priority(adapter), gh.AGENT_PRIORITY)


class VerbForgePriorityTest(unittest.TestCase):
    """Every verb and in-pass forge reads review threads on the agent share.

    One test per production forge with a recording fake: dropping one
    `priority` argument silently returns merges to the loop share, so
    each wiring pins the class its review read draws.
    """

    def threads_priority(self, forge_adapter):
        seen = {}

        def fake_graphql(query, **kwargs):
            seen.update(kwargs)
            return threads_data(decision="APPROVED")

        with mock.patch.object(gh, "graphql_with_reset_wait", side_effect=fake_graphql):
            threads = forge_adapter.review_threads("acme/lib", 7)
        self.assertFalse(threads.change_requested)
        return seen.get("priority")

    def test_merge_forge_reads_on_the_agent_share(self):
        from korapy import mergecli

        self.assertEqual(self.threads_priority(mergecli._production_forge()), gh.AGENT_PRIORITY)

    def test_bounded_merge_forge_reads_on_the_agent_share(self):
        from korapy import mergecli

        self.assertEqual(self.threads_priority(mergecli._production_forge(0)), gh.AGENT_PRIORITY)

    def test_gc_forge_reads_on_the_agent_share(self):
        from korapy import gccli

        self.assertEqual(self.threads_priority(gccli._production_forge()), gh.AGENT_PRIORITY)

    def test_review_forge_reads_on_the_agent_share(self):
        from korapy import reviewcli

        self.assertEqual(self.threads_priority(reviewcli._production_forge()), gh.AGENT_PRIORITY)

    def test_new_forge_reads_on_the_agent_share(self):
        from korapy import new

        self.assertEqual(self.threads_priority(new._production_forge()), gh.AGENT_PRIORITY)

    def test_github_forge_reads_on_the_agent_share(self):
        from korapy import trackers

        self.assertEqual(self.threads_priority(trackers.production_forge()), gh.AGENT_PRIORITY)

    def test_drive_forge_reads_on_the_agent_share(self):
        from korapy import drivehub

        self.assertEqual(self.threads_priority(drivehub.in_pass_forge()), gh.AGENT_PRIORITY)

    def test_http_github_forge_reads_on_the_agent_share(self):
        from korapy import trackers
        from korapy.github import transport as ghtransport

        class FakeTransport:
            def __call__(self, args, **kwargs):
                raise AssertionError("review read must go through graphql_with_reset_wait")

        with mock.patch.object(ghtransport, "http_selected", return_value=True):
            with mock.patch.object(ghtransport, "HttpTransport", return_value=FakeTransport()):
                forged = trackers.production_forge()
        self.assertEqual(self.threads_priority(forged), gh.AGENT_PRIORITY)

    def test_http_drive_forge_reads_on_the_agent_share(self):
        from korapy import drivehub

        class FakeTransport:
            def __call__(self, args, **kwargs):
                raise AssertionError("review read must go through graphql_with_reset_wait")

        forged = drivehub.in_pass_forge(
            resolved={"github.transport": "http"}, carried=FakeTransport()
        )
        self.assertEqual(self.threads_priority(forged), gh.AGENT_PRIORITY)

    def test_gh_drive_forge_reads_on_the_agent_share(self):
        from korapy import drivehub

        forged = drivehub.in_pass_forge(resolved={"github.transport": "gh"})
        self.assertEqual(self.threads_priority(forged), gh.AGENT_PRIORITY)

    def test_agent_review_read_reaches_the_bucket(self):
        """End to end: the merge forge's review read acquires as agent."""

        from korapy import mergecli

        priorities = []

        class RecordingPacer:
            def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
                priorities.append((resource, priority))

            def cooldown(self, seconds):
                return None

            def note_reported(self, resource, remaining, reset_epoch):
                return None

        payload = json.dumps({"data": threads_data(decision="APPROVED")})
        with mock.patch.object(gh, "_pacer", return_value=RecordingPacer()):
            with mock.patch.object(gh, "run", return_value=payload):
                with mock.patch.object(gh, "_default_budget_s", return_value=0):
                    threads = mergecli._production_forge().review_threads("acme/lib", 7)
        self.assertFalse(threads.change_requested)
        self.assertEqual(priorities, [("graphql", gh.AGENT_PRIORITY)])


class FakeForgeReadsTest(unittest.TestCase):
    def test_review_threads_default_clear(self):
        fake = FakeForge(pulls=[make_pr()])
        self.assertEqual(fake.review_threads("acme/lib", 7), forge.ReviewThreads(0, 0, False))

    def test_review_threads_round_trip(self):
        staged = forge.ReviewThreads(1, 0, False)
        fake = FakeForge(pulls=[make_pr()], threads={("acme/lib", 7): staged})
        self.assertEqual(fake.review_threads("acme/lib", 7), staged)
        self.assertEqual(fake.threads_requested, [("acme/lib", 7)])

    def test_review_threads_of_a_missing_pr_is_forge_error(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeError):
            fake.review_threads("acme/lib", 9)

    def test_review_threads_fail_names_raise_forge_error(self):
        fake = FakeForge(pulls=[make_pr()], fail={"review_threads"})
        with self.assertRaises(forge.ForgeError):
            fake.review_threads("acme/lib", 7)

    def test_changed_files_default_empty(self):
        fake = FakeForge(pulls=[make_pr()])
        self.assertEqual(fake.changed_files("acme/lib", 7), ())

    def test_changed_files_round_trip(self):
        fake = FakeForge(pulls=[make_pr()], files={("acme/lib", 7): ("src/korapy/merge.py",)})
        self.assertEqual(fake.changed_files("acme/lib", 7), ("src/korapy/merge.py",))
        self.assertEqual(fake.files_requested, [("acme/lib", 7)])

    def test_changed_files_of_a_missing_pr_is_forge_error(self):
        fake = FakeForge(pulls=[make_pr()])
        with self.assertRaises(forge.ForgeError):
            fake.changed_files("acme/lib", 9)

    def test_changed_files_fail_names_raise_forge_error(self):
        fake = FakeForge(pulls=[make_pr()], fail={"changed_files"})
        with self.assertRaises(forge.ForgeError):
            fake.changed_files("acme/lib", 7)


if __name__ == "__main__":
    unittest.main()
