"""The five `korapy github` verbs for scripts: state, merge, labels, comment, limits.

Fake forge, tracker, rate reader and locker seams only. No test runs a
real `gh`, touches the network, or reaches a real repository; importing
``tests.test_tracker`` installs the suite-wide tripwire.
"""

import ast
import contextlib
import io
import json
import os
import tempfile
import unittest

from korapy import forge as forge_iface
from korapy import githubcli
from korapy import merge
from korapy import tracker as track_iface
from korapy.github import forge as ghforge

REPO = "acme/app"
NUMBER = 7
HEAD = "a" * 40
MERGE_SHA = "b" * 40

RATE_404 = "gh: Not Found (HTTP 404) maybe"
RATE_UNREACHABLE = "gh: connection refused"


def make_pr(state=forge_iface.OPEN, head=HEAD, sha=MERGE_SHA):
    """One open PR at the pinned head, or a merged one when asked."""
    return forge_iface.PullRequest(
        repo=REPO,
        number=NUMBER,
        state=state,
        base_ref="main",
        base_sha="c" * 40,
        head_ref="work",
        head_sha=head,
        author="alice",
        from_fork=False,
        labels=(),
        checks_state="passing",
        merge_sha=sha if state == forge_iface.MERGED else None,
    )


def make_item(labels=("ready",)):
    """One tracker item carrying the given label names."""
    return track_iface.TrackerItem(
        repo=REPO,
        number=NUMBER,
        kind="issue",
        title="Title",
        body="Body",
        state="open",
        author="alice",
        labels=tuple(labels),
        priority="",
        assignees=(),
        url="https://example.com/acme/app/7",
        updated_at=1700000000.0,
        from_fork=False,
    )


class FakeForge:
    """A forge double with a programmed PR, merge refusal and failure.

    ``commits`` stages ``{sha: parents}`` for the merge-commit parent
    check, mirroring the adapter: a merge-commit short-circuit
    re-verifies the recorded parents include the pinned head, like
    ``GithubForge.merge`` does. A squash never reads commits.
    """

    def __init__(self, pr=None, *, pr_error=None, merge_error=None, commits=None):
        self.pr = pr
        self.pr_error = pr_error
        self.merge_error = merge_error
        self.commits = dict(commits or {})
        self.requested = []
        self.merges = []

    def pull_request(self, repo, number):
        self.requested.append((repo, number))
        if self.pr_error is not None:
            raise self.pr_error
        if self.pr is None:
            raise forge_iface.ForgeError(f"forge unreachable: {RATE_404}")
        return self.pr

    def merge(self, repo, number, *, head_sha, method):
        self.merges.append((repo, number, head_sha, method))
        if self.pr_error is not None:
            raise self.pr_error
        if self.merge_error is not None:
            raise self.merge_error
        if self.pr is None:
            raise forge_iface.ForgeError(f"forge unreachable: {RATE_404}")
        if self.pr.state == forge_iface.MERGED:
            if self.pr.head_sha != head_sha:
                raise forge_iface.ForgeRefused(f"PR {number} head moved")
            if self.pr.merge_sha is None:
                raise forge_iface.ForgeRefused(f"PR {number} is merged with no recorded merge sha")
            if method == "merge":
                self._check_merge_parents(number, self.pr.merge_sha, head_sha)
            return self.pr.merge_sha
        if self.pr.state != forge_iface.OPEN or self.pr.head_sha != head_sha:
            raise forge_iface.ForgeRefused(f"PR {number} is {self.pr.state}")
        if method == "merge":
            self.commits[MERGE_SHA] = (self.pr.base_sha, head_sha)
            self._check_merge_parents(number, MERGE_SHA, head_sha)
        return MERGE_SHA

    def _check_merge_parents(self, number, reported, head_sha):
        """Require the recorded merge commit's parents to include the head.

        The fake's analog of the adapter's commit read: an unrecorded
        commit, or parents skipping the pinned head, is ``ForgeError``,
        never a refusal, as in production.
        """
        try:
            parents = self.commits[reported]
        except KeyError:
            raise forge_iface.ForgeError(
                f"PR {number} merge unverified: no recorded parents for {reported}"
            ) from None
        shas = [ghforge._sha(parent, f"PR {number} merge parent") for parent in parents]
        if head_sha not in shas:
            raise forge_iface.ForgeError(
                f"PR {number} merge unverified: {head_sha} is no parent of {reported}"
            )


class FakeTracker:
    """A tracker double with programmed items, comments and failures."""

    def __init__(self, item=None, comments=(), *, error=None, list_error=None, post_error=None):
        self.item_value = item
        self.comment_bodies = list(comments)
        self.error = error
        self.list_error = list_error
        self.post_error = post_error
        self.calls = []
        self.posted = []

    def item(self, repo, number):
        self.calls.append(("item", repo, number))
        if self.error is not None:
            raise self.error
        if self.item_value is None:
            raise track_iface.TrackerError("tracker unreachable: missing")
        return self.item_value

    def comments(self, repo, number):
        self.calls.append(("comments", repo, number))
        if self.list_error is not None:
            raise self.list_error
        if self.error is not None:
            raise self.error
        return tuple(self.comment_bodies)

    def comment(self, repo, number, body):
        self.calls.append(("comment", repo, number, body))
        if self.post_error is not None:
            raise self.post_error
        if self.error is not None:
            raise self.error
        self.posted.append(body)

    def add_label(self, repo, number, label):
        self.calls.append(("add_label", repo, number, label))
        if self.error is not None:
            raise self.error

    def remove_label(self, repo, number, label):
        self.calls.append(("remove_label", repo, number, label))
        if self.error is not None:
            raise self.error


class FakeLock:
    """A locker double: records the repo, or raises the programmed error."""

    def __init__(self, error=None):
        self.error = error
        self.repos = []

    @contextlib.contextmanager
    def __call__(self, repo):
        self.repos.append(repo)
        if self.error is not None:
            raise self.error
        yield


def run_pr_state(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.pr_state(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_pr_merge(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.pr_merge(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_issue_labels(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.issue_labels(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_comment(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.comment(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


def run_rate_limit(*args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    code = githubcli.rate_limit(*args, out=out, err=err, **kwargs)
    return code, out.getvalue(), err.getvalue()


class PrStateTest(unittest.TestCase):
    def test_an_open_pr_reports_its_state(self):
        code, out, err = run_pr_state(REPO, NUMBER, forge=FakeForge(make_pr()))
        self.assertEqual(code, 0)
        self.assertEqual(out, "open\n")
        self.assertEqual(err, "")

    def test_json_reports_the_pr(self):
        code, out, _ = run_pr_state(REPO, NUMBER, forge=FakeForge(make_pr()), json_mode=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["state"], "open")
        self.assertEqual(payload["head_sha"], HEAD)
        self.assertEqual(payload["repo"], REPO)
        self.assertEqual(payload["number"], NUMBER)

    def test_a_missing_pr_is_exit_1_never_3(self):
        code, _, err = run_pr_state(REPO, NUMBER, forge=FakeForge(None))
        self.assertEqual(code, 1)
        self.assertIn("no such PR", err)

    def test_an_unreachable_forge_is_exit_3(self):
        forge = FakeForge(make_pr(), pr_error=forge_iface.ForgeError(RATE_UNREACHABLE))
        code, _, err = run_pr_state(REPO, NUMBER, forge=forge)
        self.assertEqual(code, 3)
        self.assertIn("unreachable", err)

    def test_a_bad_repo_is_exit_4(self):
        forge = FakeForge(make_pr())
        code, _, err = run_pr_state("not a repo", NUMBER, forge=forge)
        self.assertEqual(code, 4)
        self.assertIn("owner/name", err)
        self.assertEqual(forge.requested, [])


class PrMergeTest(unittest.TestCase):
    def test_a_fresh_merge_holds_the_lock_and_reports_the_sha(self):
        forge = FakeForge(make_pr())
        lock = FakeLock()
        code, out, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=lock
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")
        self.assertEqual(err, "")
        self.assertEqual(lock.repos, [REPO])
        self.assertEqual(forge.merges, [(REPO, NUMBER, HEAD, "squash")])
        self.assertEqual(forge.requested, [])

    def test_an_already_merged_pr_reports_merged_without_a_pre_read(self):
        forge = FakeForge(make_pr(state=forge_iface.MERGED))
        lock = FakeLock()
        code, out, _ = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=lock
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")
        self.assertEqual(lock.repos, [REPO])
        self.assertEqual(len(forge.merges), 1)
        self.assertEqual(forge.requested, [])

    def test_a_moved_head_is_refused(self):
        forge = FakeForge(make_pr(head="d" * 40))
        code, _, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 1)
        self.assertIn("refused", err)
        self.assertEqual(len(forge.merges), 1)

    def test_an_already_merged_merge_commit_with_head_parent_reports_merged(self):
        forge = FakeForge(
            make_pr(state=forge_iface.MERGED),
            commits={MERGE_SHA: ("c" * 40, HEAD)},
        )
        code, out, _ = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="merge", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")

    def test_an_already_merged_merge_commit_without_head_parent_is_unreachable(self):
        forge = FakeForge(
            make_pr(state=forge_iface.MERGED),
            commits={MERGE_SHA: ("c" * 40, "d" * 40)},
        )
        code, _, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="merge", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 3)
        self.assertIn("unverified", err)

    def test_an_already_merged_merge_commit_without_recorded_parents_is_unreachable(self):
        forge = FakeForge(make_pr(state=forge_iface.MERGED))
        code, _, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="merge", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 3)
        self.assertIn("unverified", err)

    def test_a_squash_short_circuit_never_checks_parents(self):
        forge = FakeForge(make_pr(state=forge_iface.MERGED))
        code, out, _ = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")

    def test_a_fresh_merge_commit_reports_the_sha(self):
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="merge", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")

    def test_an_already_merged_pr_without_a_merge_sha_is_refused(self):
        for method in ("squash", "merge"):
            forge = FakeForge(make_pr(state=forge_iface.MERGED, sha=None))
            code, _, err = run_pr_merge(
                REPO, NUMBER, head=HEAD, method=method, forge=forge, locker=FakeLock()
            )
            self.assertEqual(code, 1)
            self.assertIn("refused", err)

    def test_a_malformed_staged_parent_is_unreachable(self):
        forge = FakeForge(
            make_pr(state=forge_iface.MERGED),
            commits={MERGE_SHA: (HEAD, "short")},
        )
        code, _, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="merge", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 3)
        self.assertIn("merge parent", err)

    def test_a_missing_pr_is_exit_1(self):
        lock = FakeLock()
        code, _, err = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD,
            method="squash",
            forge=FakeForge(None),
            locker=lock,
        )
        self.assertEqual(code, 1)
        self.assertIn("no such PR", err)
        self.assertEqual(lock.repos, [REPO])

    def test_an_uppercase_head_merges_the_lowercased_pin(self):
        forge = FakeForge(make_pr())
        code, out, _ = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD.upper(),
            method="squash",
            forge=forge,
            locker=FakeLock(),
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"merged {MERGE_SHA}\n")
        self.assertEqual(forge.merges, [(REPO, NUMBER, HEAD, "squash")])

    def test_a_post_lock_missing_pr_is_exit_1(self):
        forge = FakeForge(
            make_pr(),
            merge_error=forge_iface.ForgeError(f"forge unreachable: {RATE_404}"),
        )
        code, _, err = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD,
            method="squash",
            forge=forge,
            locker=FakeLock(),
        )
        self.assertEqual(code, 1)
        self.assertIn("no such PR", err)

    def test_an_unreachable_forge_is_exit_3(self):
        forge = FakeForge(make_pr(), pr_error=forge_iface.ForgeError(RATE_UNREACHABLE))
        code, _, _ = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 3)

    def test_a_held_lock_is_exit_2_and_merges_nothing(self):
        forge = FakeForge(make_pr())
        lock = FakeLock(error=merge.MergeBusy("another merger holds the lock: try later"))
        code, _, err = run_pr_merge(
            REPO, NUMBER, head=HEAD, method="squash", forge=forge, locker=lock
        )
        self.assertEqual(code, 2)
        self.assertIn("another merger", err)
        self.assertEqual(forge.merges, [])

    def test_a_bad_head_is_exit_4(self):
        forge = FakeForge(make_pr())
        code, _, err = run_pr_merge(
            REPO,
            NUMBER,
            head="short",
            method="squash",
            forge=forge,
            locker=FakeLock(),
        )
        self.assertEqual(code, 4)
        self.assertEqual(forge.requested, [])
        self.assertEqual(forge.merges, [])

    def test_a_bad_method_is_exit_4(self):
        forge = FakeForge(make_pr())
        code, _, err = run_pr_merge(
            REPO,
            NUMBER,
            head=HEAD,
            method="rebase",
            forge=forge,
            locker=FakeLock(),
        )
        self.assertEqual(code, 4)
        self.assertEqual(forge.requested, [])

    def test_a_bad_repo_is_exit_4(self):
        forge = FakeForge(make_pr())
        code, _, _ = run_pr_merge(
            "nope",
            NUMBER,
            head=HEAD,
            method="squash",
            forge=forge,
            locker=FakeLock(),
        )
        self.assertEqual(code, 4)
        self.assertEqual(forge.requested, [])


class IssueLabelsTest(unittest.TestCase):
    def test_a_read_lists_one_label_per_line(self):
        tracker = FakeTracker(make_item(("ready", "priority:high")))
        code, out, err = run_issue_labels(REPO, NUMBER, tracker=tracker)
        self.assertEqual(code, 0)
        self.assertEqual(out, "ready\npriority:high\n")
        self.assertEqual(err, "")
        self.assertIn(("item", REPO, NUMBER), tracker.calls)

    def test_a_missing_item_is_exit_3(self):
        tracker = FakeTracker(None)
        code, _, _ = run_issue_labels(REPO, NUMBER, tracker=tracker)
        self.assertEqual(code, 3)

    def test_a_rejected_read_is_exit_1(self):
        tracker = FakeTracker(make_item(), error=track_iface.TrackerRejected("rejected"))
        code, _, _ = run_issue_labels(REPO, NUMBER, tracker=tracker)
        self.assertEqual(code, 1)

    def test_an_add_reports_what_it_added(self):
        tracker = FakeTracker(make_item())
        code, out, _ = run_issue_labels(REPO, NUMBER, tracker=tracker, add="needs-decision")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"added needs-decision to {REPO}#{NUMBER}\n")
        self.assertIn(("add_label", REPO, NUMBER, "needs-decision"), tracker.calls)

    def test_a_remove_reports_what_it_removed(self):
        tracker = FakeTracker(make_item())
        code, out, _ = run_issue_labels(REPO, NUMBER, tracker=tracker, remove="needs-decision")
        self.assertEqual(code, 0)
        self.assertEqual(out, f"removed needs-decision from {REPO}#{NUMBER}\n")
        self.assertIn(("remove_label", REPO, NUMBER, "needs-decision"), tracker.calls)

    def test_add_and_remove_together_is_exit_4(self):
        tracker = FakeTracker(make_item())
        code, _, err = run_issue_labels(
            REPO,
            NUMBER,
            tracker=tracker,
            add="needs-decision",
            remove="needs-decision",
        )
        self.assertEqual(code, 4)
        self.assertIn("--add", err)
        self.assertEqual([call for call in tracker.calls if call[0] != "item"], [])

    def test_a_rejected_write_is_exit_1(self):
        tracker = FakeTracker(make_item(), error=track_iface.TrackerRejected("rejected"))
        code, _, _ = run_issue_labels(REPO, NUMBER, tracker=tracker, add="needs-decision")
        self.assertEqual(code, 1)

    def test_an_unreachable_write_is_exit_3(self):
        tracker = FakeTracker(make_item(), error=track_iface.TrackerError("down"))
        code, _, _ = run_issue_labels(REPO, NUMBER, tracker=tracker, add="needs-decision")
        self.assertEqual(code, 3)

    def test_a_refused_name_is_exit_4(self):
        tracker = FakeTracker(make_item(), error=ValueError("refusing"))
        code, _, _ = run_issue_labels(REPO, NUMBER, tracker=tracker, add="ci:custom")
        self.assertEqual(code, 4)

    def test_a_bad_repo_is_exit_4(self):
        tracker = FakeTracker(make_item())
        code, _, _ = run_issue_labels("nope", NUMBER, tracker=tracker)
        self.assertEqual(code, 4)
        self.assertEqual(tracker.calls, [])


class CommentTest(unittest.TestCase):
    def test_a_post_lists_first_then_posts(self):
        tracker = FakeTracker(make_item(), comments=("hello",))
        code, out, _ = run_comment(REPO, NUMBER, body="the decision", tracker=tracker)
        self.assertEqual(code, 0)
        self.assertEqual(out, f"posted to {REPO}#{NUMBER}\n")
        self.assertEqual(tracker.calls[0], ("comments", REPO, NUMBER))
        self.assertIn(("comment", REPO, NUMBER, "the decision"), tracker.calls)
        self.assertEqual(tracker.posted, ["the decision"])

    def test_an_expected_line_already_posted_posts_nothing(self):
        tracker = FakeTracker(make_item(), comments=("first", "the decision"))
        code, out, _ = run_comment(
            REPO,
            NUMBER,
            body="the decision",
            expect="the decision",
            tracker=tracker,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"already posted to {REPO}#{NUMBER}\n")
        self.assertEqual(tracker.posted, [])

    def test_a_missing_expected_line_posts(self):
        tracker = FakeTracker(make_item(), comments=("first",))
        code, out, _ = run_comment(
            REPO,
            NUMBER,
            body="the decision",
            expect="the decision",
            tracker=tracker,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"posted to {REPO}#{NUMBER}\n")
        self.assertEqual(tracker.posted, ["the decision"])

    def test_a_substring_of_a_longer_line_still_posts(self):
        tracker = FakeTracker(make_item(), comments=("not done yet",))
        code, out, _ = run_comment(
            REPO,
            NUMBER,
            body="done",
            expect="done",
            tracker=tracker,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"posted to {REPO}#{NUMBER}\n")
        self.assertEqual(tracker.posted, ["done"])

    def test_an_expected_line_inside_a_longer_body_posts_nothing(self):
        tracker = FakeTracker(make_item(), comments=("notes\nthe decision\ntail",))
        code, out, _ = run_comment(
            REPO,
            NUMBER,
            body="the decision",
            expect="the decision",
            tracker=tracker,
        )
        self.assertEqual(code, 0)
        self.assertEqual(out, f"already posted to {REPO}#{NUMBER}\n")
        self.assertEqual(tracker.posted, [])

    def test_a_blank_expect_is_exit_4_and_posts_nothing(self):
        for blank in ("", "   "):
            tracker = FakeTracker(make_item(), comments=("hello",))
            code, _, err = run_comment(
                REPO,
                NUMBER,
                body="the decision",
                expect=blank,
                tracker=tracker,
            )
            self.assertEqual(code, 4, msg=f"expect={blank!r}")
            self.assertIn("--expect", err)
            self.assertEqual(tracker.posted, [])
            self.assertEqual(tracker.calls, [])

    def test_a_multiline_expect_is_exit_4_and_posts_nothing(self):
        for expect in ("first\nsecond", "first\r\nsecond", "trailing\n", "first\x0bsecond"):
            tracker = FakeTracker(make_item(), comments=("first\nsecond",))
            code, _, err = run_comment(
                REPO,
                NUMBER,
                body="the decision",
                expect=expect,
                tracker=tracker,
            )
            self.assertEqual(code, 4, msg=f"expect={expect!r}")
            self.assertIn("--expect", err)
            self.assertEqual(tracker.posted, [])
            self.assertEqual(tracker.calls, [])

    def test_an_empty_body_is_exit_4_and_lists_nothing(self):
        tracker = FakeTracker(make_item(), comments=("hello",))
        code, _, err = run_comment(REPO, NUMBER, body="", tracker=tracker)
        self.assertEqual(code, 4)
        self.assertIn("empty body", err)
        self.assertEqual(tracker.posted, [])
        self.assertEqual(tracker.calls, [])

    def test_an_empty_body_file_is_exit_4_and_lists_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-verbs-") as tmp:
            path = os.path.join(tmp, "body.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("")
            tracker = FakeTracker(make_item(), comments=("hello",))
            code, _, err = run_comment(REPO, NUMBER, body_file=path, tracker=tracker)
        self.assertEqual(code, 4)
        self.assertIn("empty body", err)
        self.assertEqual(tracker.posted, [])
        self.assertEqual(tracker.calls, [])

    def test_a_body_file_posts_its_text(self):
        with tempfile.TemporaryDirectory(prefix="korapy-verbs-") as tmp:
            path = os.path.join(tmp, "body.md")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("filed decision")
            tracker = FakeTracker(make_item())
            code, out, _ = run_comment(REPO, NUMBER, body_file=path, tracker=tracker)
        self.assertEqual(code, 0)
        self.assertEqual(tracker.posted, ["filed decision"])

    def test_body_and_body_file_together_is_exit_4(self):
        tracker = FakeTracker(make_item())
        code, _, _ = run_comment(REPO, NUMBER, body="x", body_file="f", tracker=tracker)
        self.assertEqual(code, 4)
        self.assertEqual(tracker.calls, [])

    def test_neither_body_nor_body_file_is_exit_4(self):
        tracker = FakeTracker(make_item())
        code, _, _ = run_comment(REPO, NUMBER, tracker=tracker)
        self.assertEqual(code, 4)
        self.assertEqual(tracker.calls, [])

    def test_an_unreadable_body_file_is_exit_4(self):
        tracker = FakeTracker(make_item())
        code, _, err = run_comment(REPO, NUMBER, body_file="/nonexistent/body.md", tracker=tracker)
        self.assertEqual(code, 4)
        self.assertIn("body-file", err)
        self.assertEqual(tracker.calls, [])

    def test_a_non_utf8_body_file_is_exit_4(self):
        with tempfile.TemporaryDirectory(prefix="korapy-verbs-") as tmp:
            path = os.path.join(tmp, "body.md")
            with open(path, "wb") as handle:
                handle.write(b"\xff\xfe not text \x80")
            tracker = FakeTracker(make_item())
            code, _, err = run_comment(REPO, NUMBER, body_file=path, tracker=tracker)
        self.assertEqual(code, 4)
        self.assertIn("body-file", err)
        self.assertEqual(tracker.posted, [])
        self.assertEqual(tracker.calls, [])

    def test_a_rejected_post_is_exit_1(self):
        tracker = FakeTracker(make_item(), error=track_iface.TrackerRejected("rejected"))
        code, _, _ = run_comment(REPO, NUMBER, body="x", tracker=tracker)
        self.assertEqual(code, 1)

    def test_an_unreachable_listing_is_exit_3(self):
        tracker = FakeTracker(make_item(), error=track_iface.TrackerError("down"))
        code, _, _ = run_comment(REPO, NUMBER, body="x", tracker=tracker)
        self.assertEqual(code, 3)

    def test_a_rejected_listing_is_exit_1(self):
        tracker = FakeTracker(make_item(), list_error=track_iface.TrackerRejected("rejected"))
        code, _, _ = run_comment(REPO, NUMBER, body="x", tracker=tracker)
        self.assertEqual(code, 1)

    def test_an_unreachable_post_is_exit_3(self):
        tracker = FakeTracker(
            make_item(),
            comments=("hello",),
            post_error=track_iface.TrackerError("down"),
        )
        code, _, _ = run_comment(REPO, NUMBER, body="x", tracker=tracker)
        self.assertEqual(code, 3)
        self.assertEqual(tracker.posted, [])


class RateLimitTest(unittest.TestCase):
    def payload(self):
        return {
            "core": {"remaining": 4999, "reset": 1700000600.0},
            "graphql": {"remaining": 99, "reset": 1700000900.0},
        }

    def test_a_reading_reports_both_resources(self):
        code, out, err = run_rate_limit(reader=lambda: self.payload())
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("core: 4999 remaining", out)
        self.assertIn("graphql: 99 remaining", out)

    def test_json_reports_remaining_and_reset(self):
        code, out, _ = run_rate_limit(reader=lambda: self.payload(), json_mode=True)
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["core"]["remaining"], 4999)
        self.assertEqual(payload["graphql"]["remaining"], 99)
        self.assertEqual(payload["core"]["reset"], 1700000600.0)

    def test_an_unreachable_tracker_is_exit_3(self):
        def fail():
            raise track_iface.TrackerError("down")

        code, _, _ = run_rate_limit(reader=fail)
        self.assertEqual(code, 3)

    def test_a_refusal_is_still_exit_3(self):
        def fail():
            raise track_iface.TrackerRejected("rejected")

        code, _, _ = run_rate_limit(reader=fail)
        self.assertEqual(code, 3)

    def test_an_unnamed_resource_reads_as_unknown(self):
        code, out, _ = run_rate_limit(reader=lambda: {"core": {"remaining": True, "reset": None}})
        self.assertEqual(code, 0)
        self.assertIn("core: unknown remaining, reset unknown", out)
        self.assertIn("graphql: unknown remaining, reset unknown", out)


class ReadRateLimitTest(unittest.TestCase):
    def test_a_full_payload_reads_both_resources(self):
        from korapy.github.retry import read_rate_limit

        payload = {
            "resources": {
                "core": {"limit": 5000, "remaining": 4999, "reset": 1700000600},
                "graphql": {"limit": 5000, "remaining": 99, "reset": 1700000900},
            }
        }
        calls = []

        def run(args):
            calls.append(list(args))
            return json.dumps(payload)

        self.assertEqual(
            read_rate_limit(run),
            {
                "core": {"remaining": 4999, "reset": 1700000600.0},
                "graphql": {"remaining": 99, "reset": 1700000900.0},
            },
        )
        self.assertEqual(calls, [["api", "rate_limit"]])

    def test_a_missing_resource_reads_as_unknown(self):
        from korapy.github.retry import read_rate_limit

        payload = {"resources": {"core": {"remaining": 7, "reset": 1700000600}}}
        got = read_rate_limit(lambda args: json.dumps(payload))
        self.assertEqual(got["graphql"], {"remaining": None, "reset": None})

    def test_a_malformed_answer_is_unavailable(self):
        from korapy.github import gh as ghmod
        from korapy.github.retry import read_rate_limit

        for text in ("not json", "[1, 2]", '{"resources": [1]}'):
            with self.assertRaises(ghmod.GhError, msg=text):
                read_rate_limit(lambda args: text)

    def test_a_failed_run_reads_as_unavailable(self):
        from korapy.github import gh as ghmod
        from korapy.github.retry import read_rate_limit

        def fail(args):
            raise ghmod.GhError("unavailable", "gh: down")

        with self.assertRaises(ghmod.GhError):
            read_rate_limit(fail)

        def blow_up(args):
            raise RuntimeError("down")

        with self.assertRaises(ghmod.GhError):
            read_rate_limit(blow_up)


class VerbErrorPrefixTest(unittest.TestCase):
    def test_a_verb_error_names_the_verb_not_setup(self):
        forge = FakeForge(make_pr())
        code, _, err = run_pr_state("not a repo", NUMBER, forge=forge)
        self.assertEqual(code, 4)
        self.assertIn("pr-state:", err)
        self.assertNotIn("setup", err)

    def test_a_pr_merge_head_error_names_pr_merge_not_setup(self):
        forge = FakeForge(make_pr())
        code, _, err = run_pr_merge(
            REPO, NUMBER, head="short", method="squash", forge=forge, locker=FakeLock()
        )
        self.assertEqual(code, 4)
        self.assertIn("pr-merge:", err)
        self.assertNotIn("setup", err)

    def test_the_setup_printer_keeps_its_prefix(self):
        out = io.StringIO()
        err = io.StringIO()
        githubcli._setup_err("no [[repo]] entries", err)
        self.assertEqual(err.getvalue(), "korapy github setup: no [[repo]] entries\n")
        self.assertEqual(out.getvalue(), "")

    def test_the_verb_printer_prints_as_is(self):
        err = io.StringIO()
        githubcli._err("pr-state: no such PR: acme/app#7", err)
        self.assertEqual(err.getvalue(), "pr-state: no such PR: acme/app#7\n")


class IsoTest(unittest.TestCase):
    def test_a_normal_epoch_formats_as_utc(self):
        self.assertEqual(githubcli._iso(1700000600.0), "2023-11-14T22:23:20Z")

    def test_an_unrepresentable_reset_reads_as_unknown(self):
        self.assertEqual(githubcli._iso(float("inf")), "unknown")
        self.assertEqual(githubcli._iso(10**20), "unknown")


class NoGhProofTest(unittest.TestCase):
    #: The one `korapy.github` module the verbs may import: the TTL file
    #: store, which knows key layouts and TTLs but no provider URL and no
    #: `gh` seam. The adapters stay imported by nobody here.
    ALLOWED_GITHUB_IMPORTS = {"korapy.github.readcache"}

    @classmethod
    def verbs_source(cls):
        import korapy.githubcli as verbs

        with open(verbs.__file__, encoding="utf-8") as handle:
            return handle.read()

    def test_no_verb_imports_the_gh_adapter(self):
        tree = ast.parse(self.verbs_source())
        imports = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if node.module:
                        imports.add(f"{node.module}.{alias.name}")
                    else:
                        imports.add(alias.name)
        bad = sorted(
            name
            for name in imports
            if name.split(".")[:2] == ["korapy", "github"]
            and name not in self.ALLOWED_GITHUB_IMPORTS
        )
        self.assertEqual(bad, [])

    def test_no_verb_builds_a_provider_url(self):
        tree = ast.parse(self.verbs_source())
        strings = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        bad = sorted({text for text in strings if "repos/" in text or "github.com" in text})
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
