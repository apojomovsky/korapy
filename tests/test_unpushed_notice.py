"""Notice unpushed local commits before counting a fix round (ticket 2236).

A worker that finishes a fix, commits locally and ends its turn without
pushing leaves the loop resuming against a pull request that did not
change: rounds are counted, the same message goes out again, and the
ticket finally goes stuck while the fix sits in the worktree. Before a
send-back or resume is counted as a round, the loop checks the
ticket's worktree: local commits ahead of the remote branch are a
distinct fact from "worker did nothing". The first resume with commits
ahead carries a push notice and is not counted; the next resume with
the same state counts. Fakes only: plain data, recording seams and
temporary repositories. No `gh`, no network, no real state dir.
"""

import io
import json
import os
import subprocess
import unittest

from korapy import dashboard, drive, drivestate
from tests import support


def git(*cmd, cwd):
    """Run git with suite identity in `cwd`; return stripped stdout."""
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=suite",
            "-c",
            "user.email=suite@korapy.invalid",
            "-c",
            "commit.gpgsign=false",
            *cmd,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def make_clone(root):
    """A bare origin plus a clone; the clone holds one unpushed commit."""
    origin = os.path.join(root, "origin")
    clone = os.path.join(root, "clone")
    git("init", "-q", "--bare", "-b", "master", origin, cwd=root)
    git("clone", "-q", origin, clone, cwd=root)
    git("commit", "-q", "--allow-empty", "-m", "one", cwd=clone)
    git("push", "-q", "origin", "master", cwd=clone)
    git("commit", "-q", "--allow-empty", "-m", "local fix", cwd=clone)
    return origin, clone


class NeedsPushNoticeTest(unittest.TestCase):
    def test_ahead_commits_with_no_prior_notice_need_the_notice(self):
        self.assertTrue(drive.needs_push_notice(2, ""))

    def test_a_single_ahead_commit_needs_the_notice(self):
        self.assertTrue(drive.needs_push_notice(1, ""))

    def test_no_ahead_commits_behaves_as_today(self):
        self.assertFalse(drive.needs_push_notice(0, ""))
        self.assertFalse(drive.needs_push_notice(None, ""))

    def test_a_repeat_resume_with_the_same_state_counts(self):
        self.assertFalse(drive.needs_push_notice(2, drive.UNPUSHED_NOTICE))

    def test_an_unrelated_last_reason_still_needs_the_notice(self):
        self.assertTrue(drive.needs_push_notice(2, "refused: busy"))

    def test_unusable_ahead_counts_never_fire(self):
        for ahead in (True, False, "2", 2.0, -1):
            with self.subTest(ahead=ahead):
                self.assertFalse(drive.needs_push_notice(ahead, ""))


class PushNoticeMessageTest(unittest.TestCase):
    def test_the_notice_names_the_count_and_the_push(self):
        message = drive.push_notice_message("app", 7, 2, False)
        self.assertIn("app#7", message)
        self.assertIn(
            "2 local commits are not pushed: push them, wait for CI in the foreground",
            message,
        )

    def test_a_single_commit_reads_singular(self):
        message = drive.push_notice_message("app", 7, 1, False)
        self.assertIn("1 local commit is not pushed", message)

    def test_a_clean_tree_carries_no_dirty_line(self):
        message = drive.push_notice_message("app", 7, 2, False)
        self.assertNotIn("dirty", message.lower())

    def test_a_dirty_tree_is_reported_separately(self):
        message = drive.push_notice_message("app", 7, 2, True)
        self.assertIn(
            "2 local commits are not pushed: push them, wait for CI in the foreground",
            message,
        )
        self.assertIn("dirty", message.lower())


class UnpushedAheadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-unpushed-")

    def test_an_unpushed_commit_counts(self):
        _origin, clone = make_clone(self.tmp.name)
        self.assertEqual(drive.unpushed_ahead(clone), 1)

    def test_a_pushed_tree_reads_zero(self):
        _origin, clone = make_clone(self.tmp.name)
        self.assertEqual(drive.unpushed_ahead(clone), 1)
        git("push", "-q", "origin", "master", cwd=clone)
        self.assertEqual(drive.unpushed_ahead(clone), 0)

    def test_an_unreadable_tree_reads_none(self):
        self.assertIsNone(drive.unpushed_ahead(os.path.join(self.tmp.name, "missing")))

    def test_a_failing_runner_reads_none(self):
        _origin, clone = make_clone(self.tmp.name)

        def run(argv):
            return subprocess.CompletedProcess(argv, 1, "", "boom")

        self.assertIsNone(drive.unpushed_ahead(clone, run=run))

    def test_an_uncountable_output_reads_none(self):
        _origin, clone = make_clone(self.tmp.name)

        def run(argv):
            return subprocess.CompletedProcess(argv, 0, "lots\n", "")

        self.assertIsNone(drive.unpushed_ahead(clone, run=run))


REPO = "app"
NUMBER = 7
SHA_A = "a" * 40
SHA_B = "b" * 40
MAX_FIX = 3


def block_record(commit=SHA_A):
    return {
        "verdict": "block",
        "reviewer": "reviewer-1",
        "author": "worker-1",
        "commit": commit,
        "findings": [
            {"severity": "high", "text": "data loss when the row is empty"},
        ],
    }


class FakeResume:
    """A `launch.resume` double: records messages, plays a failure."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, repo, number, message):
        self.calls.append((repo, number, message))
        if self.error is not None:
            raise self.error
        return f"resumed-{number}"


class FakeLaunch:
    """A fresh-launch double for the resume fallback."""

    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, repo, number, message):
        self.calls.append((repo, number, message))
        if self.error is not None:
            raise self.error
        return f"launched-{number}"


def sendback(stage, event, resume, launcher, **fields):
    """`drive.sendback_fix_round` with test defaults."""
    values = {
        "stored_head": SHA_A,
        "stored_rounds": 0,
        "observed_head": SHA_A,
        "max_fix_rounds": MAX_FIX,
        "resume_fn": resume,
        "launch_fn": launcher,
        "stamps": (),
        "now": 2000.0,
    }
    values.update(fields)
    return drive.sendback_fix_round(REPO, NUMBER, stage, event, **values)


class SendbackUnpushedTest(unittest.TestCase):
    def test_ahead_commits_send_the_push_notice_without_counting(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            local_ahead=2,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertTrue(result.notice)
        self.assertEqual(len(resume.calls), 1)
        self.assertEqual(launcher.calls, [])
        _repo, _number, message = resume.calls[0]
        self.assertIn(
            "2 local commits are not pushed: push them, wait for CI in the foreground",
            message,
        )
        self.assertNotIn("data loss", message)
        self.assertEqual(result.message, message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 0))
        self.assertFalse(result.limit_fired)
        self.assertEqual(result.stamps, ())

    def test_a_repeat_notice_resume_counts_like_today(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            local_ahead=2,
            last_reason=drive.UNPUSHED_NOTICE,
        )
        self.assertEqual(result.outcome, "resumed")
        self.assertFalse(result.notice)
        _repo, _number, message = resume.calls[0]
        self.assertIn("data loss when the row is empty", message)
        self.assertEqual((result.stage, result.rounds), ("sent_back", 1))

    def test_no_ahead_commits_behaves_as_today(self):
        for ahead in (0, None):
            with self.subTest(ahead=ahead):
                resume, launcher = FakeResume(), FakeLaunch()
                result = sendback(
                    "in_review",
                    "record_block",
                    resume,
                    launcher,
                    record=block_record(),
                    local_ahead=ahead,
                )
                self.assertEqual(result.outcome, "resumed")
                self.assertFalse(result.notice)
                self.assertEqual((result.stage, result.rounds), ("sent_back", 1))
                self.assertIn("data loss when the row is empty", resume.calls[0][2])

    def test_a_dirty_tree_is_reported_beside_the_push_line(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            local_ahead=2,
            local_dirty=True,
        )
        self.assertTrue(result.notice)
        _repo, _number, message = resume.calls[0]
        self.assertIn("2 local commits are not pushed", message)
        self.assertIn("dirty", message.lower())

    def test_a_new_head_with_a_notice_resets_without_counting(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(commit=SHA_B),
            stored_rounds=MAX_FIX,
            observed_head=SHA_B,
            local_ahead=1,
        )
        self.assertTrue(result.notice)
        self.assertEqual(result.rounds, 0)
        self.assertFalse(result.limit_fired)
        self.assertIn("1 local commit is not pushed", resume.calls[0][2])

    def test_a_notice_without_a_fix_event_never_resumes(self):
        resume, launcher = FakeResume(), FakeLaunch()
        result = sendback(
            "verdict_ready",
            None,
            resume,
            launcher,
            local_ahead=3,
        )
        self.assertEqual(result.outcome, "noop")
        self.assertFalse(result.notice)
        self.assertEqual(resume.calls, [])
        self.assertEqual(launcher.calls, [])

    def test_a_refused_notice_resume_calls_no_launch(self):
        from korapy import launch

        resume = FakeResume(error=launch.HeldError("ticket is held"))
        launcher = FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            local_ahead=2,
        )
        self.assertEqual(result.outcome, "refused")
        self.assertFalse(result.notice)
        self.assertEqual(launcher.calls, [])
        self.assertIn("2 local commits are not pushed", result.message)

    def test_a_notice_launch_fallback_consumes_budget_but_not_the_round(self):
        from korapy import launch

        resume = FakeResume(error=launch.LaunchError("no worker session to resume"))
        launcher = FakeLaunch()
        result = sendback(
            "in_review",
            "record_block",
            resume,
            launcher,
            record=block_record(),
            local_ahead=2,
        )
        self.assertEqual(result.outcome, "launched")
        self.assertTrue(result.notice)
        self.assertEqual(len(launcher.calls), 1)
        self.assertIn("2 local commits are not pushed", launcher.calls[0][2])
        self.assertEqual(result.rounds, 0)
        self.assertEqual(len(result.stamps), 1)


def live_entry(note="", last_seen=None, outcome=None):
    return {
        "id": "a1",
        "role": "worker",
        "note": note,
        "last_seen": 1_800_000_000.0 - 10 if last_seen is None else last_seen,
        "started_at": 1_800_000_000.0 - 100,
        "ended_at": None,
        "outcome": outcome,
    }


class PushNoticeMapTest(unittest.TestCase):
    def test_record_keeps_the_count_for_the_doing_line(self):
        saved = drive.record_push_notice({}, "app", 7, now=2000.0, ahead=2)
        self.assertEqual(saved, {("app", 7): {"at": 2000.0, "ahead": 2}})

    def test_a_second_record_refreshes_instead_of_doubling(self):
        saved = drive.record_push_notice({}, "app", 7, now=2000.0, ahead=2)
        refreshed = drive.record_push_notice(saved, "app", 7, now=2010.0, ahead=1)
        self.assertEqual(refreshed, {("app", 7): {"at": 2010.0, "ahead": 1}})

    def test_drop_clears_a_clean_tree(self):
        saved = drive.record_push_notice({}, "app", 7, now=2000.0, ahead=2)
        self.assertEqual(drive.drop_push_notice(saved, "app", 7), {})
        self.assertEqual(drive.drop_push_notice({}, "app", 7), {})

    def test_prune_keeps_only_claimed_tickets(self):
        saved = drive.record_push_notice({}, "app", 7, now=2000.0, ahead=2)
        saved = drive.record_push_notice(saved, "app", 8, now=2000.0, ahead=1)
        self.assertEqual(
            drive.prune_push_notices(saved, [("app", 7)]),
            {("app", 7): {"at": 2000.0, "ahead": 2}},
        )
        self.assertEqual(drive.prune_push_notices(saved, []), {})

    def test_load_reads_counts_and_legacy_entries(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="korapy-notices-") as tmp:
            path = os.path.join(tmp, "notices.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(
                    '{"app#7": {"at": 2000.0, "ahead": 2}, '
                    '"app#8": {"at": 2000.0}, '
                    '"bogus": {"at": 1.0}, '
                    '"app#x": {"at": 1.0, "ahead": 1}}'
                )
            self.assertEqual(
                drivestate.load_push_notices(path),
                {
                    ("app", 7): {"at": 2000.0, "ahead": 2},
                    ("app", 8): {"at": 2000.0, "ahead": None},
                },
            )
            missing = os.path.join(tmp, "missing.json")
            self.assertEqual(drivestate.load_push_notices(missing), {})


class UnpushedDoingTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def test_a_live_worker_with_unpushed_commits_shows_the_count(self):
        panel = dashboard.agent_state(
            live_entry(note="working on the fix"), "live", self.NOW, unpushed=2
        )
        self.assertIn("2 local commits unpushed", panel["doing"])

    def test_a_finished_worker_with_unpushed_commits_shows_the_count(self):
        panel = dashboard.agent_state(live_entry(outcome="ok"), "finished", self.NOW, unpushed=3)
        self.assertIn("3 local commits unpushed", panel["doing"])

    def test_a_single_commit_reads_singular(self):
        panel = dashboard.agent_state(live_entry(), "live", self.NOW, unpushed=1)
        self.assertIn("1 local commit unpushed", panel["doing"])

    def test_no_unpushed_commits_behaves_as_today(self):
        for unpushed in (0, None):
            with self.subTest(unpushed=unpushed):
                panel = dashboard.agent_state(
                    live_entry(note="working on the fix"),
                    "live",
                    self.NOW,
                    unpushed=unpushed,
                )
                self.assertEqual(panel["doing"], "working on the fix")
        panel = dashboard.agent_state(live_entry(outcome="ok"), "finished", self.NOW, unpushed=0)
        self.assertEqual(panel["doing"], "unknown")

    def test_a_stale_worker_never_shows_the_count(self):
        panel = dashboard.agent_state(live_entry(), "stale", self.NOW, unpushed=2)
        self.assertNotIn("unpushed", panel["doing"])


def snap_entry(agent_id, state="live", repo="repo-a", number=1):
    ended = 1_800_000_000.0 - 5 if state == "finished" else None
    return {
        "id": agent_id,
        "runtime": "omp",
        "role": "worker",
        "profile": None,
        "ticket": {"project": "proj-a", "repo": repo, "number": number},
        "ticket_source": "explicit",
        "model": "m1",
        "parent": None,
        "pid": None,
        "transcript": None,
        "host": "host-1",
        "started_at": 1_800_000_000.0 - 100,
        "last_seen": 1_800_000_000.0 - 10,
        "note": "working",
        "ended_at": ended,
        "outcome": "ok" if state == "finished" else None,
        "pr": None,
        "unit_cpu_s": None,
        "unit_cpu_at": None,
    }


class UnpushedSnapshotTest(unittest.TestCase):
    NOW = 1_800_000_000.0

    def test_a_row_with_unpushed_commits_shows_the_count(self):
        from korapy import snapshot

        row = snapshot._agent_row(snap_entry("a1"), "live", self.NOW, unpushed=2)
        self.assertIn("2 local commits unpushed", row["doing"])
        self.assertIn("2 local commits unpushed", row["activity"])

    def test_a_finished_row_with_unpushed_commits_shows_the_count(self):
        from korapy import snapshot

        row = snapshot._agent_row(snap_entry("a1"), "finished", self.NOW, unpushed=1)
        self.assertIn("1 local commit unpushed", row["doing"])

    def test_a_row_without_unpushed_commits_behaves_as_today(self):
        from korapy import snapshot

        row = snapshot._agent_row(snap_entry("a1"), "live", self.NOW)
        self.assertEqual(row["doing"], "working")
        row = snapshot._agent_row(snap_entry("a1"), "live", self.NOW, unpushed=0)
        self.assertEqual(row["doing"], "working")

    def test_the_header_join_threads_counts_by_tracker_key(self):
        from korapy import snapshot

        _header, rows = snapshot._agents_and_header(
            [(snap_entry("a1"), "live"), (snap_entry("a2", repo="repo-b"), "live")],
            self.NOW,
            unpushed_by_key={("repo-a", 1): 3},
        )
        by_id = {row["id"]: row for row in rows}
        self.assertIn("3 local commits unpushed", by_id["a1"]["doing"])
        self.assertNotIn("unpushed", by_id["a2"]["doing"])

    def test_the_default_join_reads_the_loops_notice_file(self):
        from unittest import mock

        from korapy import snapshot

        tmp = support.tmp_dir(self, "korapy-unpushed-snap-")
        path = os.path.join(tmp.name, "notices.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "repo-a#1": {"at": 100.0, "ahead": 2},
                    "repo-b#2": {"at": 100.0, "ahead": 0},
                    "repo-c#3": {"at": 100.0, "ahead": 5},
                },
                handle,
            )
        rows = [
            (snap_entry("a1"), "live"),
            (snap_entry("a2", repo="repo-b", number=2), "finished"),
            (snap_entry("a3", repo="repo-c", number=3), "stale"),
        ]
        with mock.patch.object(drivestate, "push_notice_path", return_value=path):
            self.assertEqual(snapshot.default_unpushed_by_key(rows, None), {("repo-a", 1): 2})

    def test_the_default_join_reads_empty_without_a_file(self):
        from unittest import mock

        from korapy import snapshot

        tmp = support.tmp_dir(self, "korapy-unpushed-snap-")
        path = os.path.join(tmp.name, "missing.json")
        rows = [(snap_entry("a1"), "live")]
        with mock.patch.object(drivestate, "push_notice_path", return_value=path):
            self.assertEqual(snapshot.default_unpushed_by_key(rows, None), {})


from korapy import registry
from tests.test_drive_stuck import AGENT as WORKER
from tests.test_drive_stuck import HOST, NOW

FINISHED = registry.FINISHED


def ahead_run(ahead, dirty=False):
    """A git-run double: `ahead` unpushed commits, dirty when asked."""

    def run(argv):
        if "rev-list" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{ahead}\n", "")
        if "status" in argv:
            return subprocess.CompletedProcess(argv, 0, " M a.py\n" if dirty else "", "")
        return subprocess.CompletedProcess(argv, 0, "3\t1\ta.py\n", "")

    return run


def failed_finished():
    return {
        "agent_states": {WORKER: (FINISHED, NOW - 10.0)},
        "finished_for": {(REPO, NUMBER): (WORKER, "worker", "failed")},
    }


class FailedResumeNoticePassTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-unpushed-resume-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_resume(self, store, **fields):
        from tests.test_drive import stored
        from tests.test_drive_claims import FakeLauncher, drive_pass
        from tests.test_tracker import FakeTracker, reading

        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        values = {
            "found": [("blue", [("app", 7, "start")])],
            "policy_dir": self.policies,
            "fake_tracker": FakeTracker([reading(repo="app", number=7, updated_at=1900.0)]),
            "launcher": launcher,
            "now": NOW,
            **failed_finished(),
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), launcher

    def test_ahead_commits_send_the_notice_without_spending_a_resume(self):
        from tests.test_drive import stored
        from tests.test_drive_stuck import claimed

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        notices = os.path.join(self.tmp.name, "push-notices.json")
        resumes = os.path.join(self.tmp.name, "worker-resumes.json")
        code, _out, launcher = self.run_resume(
            store,
            worker_resume_state_path=resumes,
            push_notice_state_path=notices,
            resume_worktree_of=lambda repo, number, title: "/wt/app-7",
            resume_git_run=ahead_run(2),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        ((key, message),) = launcher.messages
        self.assertEqual(key, ("app", 7))
        self.assertIn(
            "2 local commits are not pushed: push them, wait for CI in the foreground",
            message,
        )
        self.assertNotIn("failed", message)
        self.assertFalse(os.path.exists(resumes))
        with open(notices, encoding="utf-8") as handle:
            saved = json.load(handle)
        self.assertIn("app#7", saved)

    def test_a_second_ahead_resume_counts_and_names_the_failure(self):
        from tests.test_drive import stored
        from tests.test_drive_stuck import claimed

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        notices = os.path.join(self.tmp.name, "push-notices.json")
        resumes = os.path.join(self.tmp.name, "worker-resumes.json")
        run = {
            "worker_resume_state_path": resumes,
            "push_notice_state_path": notices,
            "resume_worktree_of": lambda repo, number, title: "/wt/app-7",
            "resume_git_run": ahead_run(2),
        }
        code, _out, _launcher = self.run_resume(store, **run)
        self.assertEqual(code, 0)
        code, out, launcher = self.run_resume(store, **run)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        ((key, message),) = launcher.messages
        self.assertEqual(key, ("app", 7))
        self.assertIn("failed", message)
        self.assertNotIn("are not pushed", message)
        self.assertIn("resume 1 of 3", out)
        self.assertEqual(
            drive.load_worker_resumes(resumes),
            {("app", 7): {"agent": WORKER, "count": 1, "at": NOW}},
        )

    def test_no_ahead_commits_behaves_as_today(self):
        from tests.test_drive import stored
        from tests.test_drive_stuck import claimed

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        resumes = os.path.join(self.tmp.name, "worker-resumes.json")
        code, out, launcher = self.run_resume(
            store,
            worker_resume_state_path=resumes,
            resume_worktree_of=lambda repo, number, title: "/wt/app-7",
            resume_git_run=ahead_run(0),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        ((key, message),) = launcher.messages
        self.assertIn("failed", message)
        self.assertNotIn("are not pushed", message)
        self.assertIn("resume 1 of 3", out)


class FixResumeNoticePassTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-unpushed-fix-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_fix(self, store, **fields):
        from tests.test_drive_claims import FakeLauncher, drive_pass
        from tests.test_tracker import FakeTracker, reading

        out, err = io.StringIO(), io.StringIO()
        launcher = FakeLauncher()
        values = {
            "found": [("blue", [("app", 7, "fix")])],
            "policy_dir": self.policies,
            "fake_tracker": FakeTracker([reading(repo="app", number=7, updated_at=1900.0)]),
            "launcher": launcher,
            "now": NOW,
            "live_units": frozenset({("app", 7)}),
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), launcher

    def test_ahead_commits_send_the_notice_without_spending_budget(self):
        from tests.test_drive import stored
        from tests.test_drive_stuck import claimed

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        notices = os.path.join(self.tmp.name, "push-notices.json")
        restarts = os.path.join(self.tmp.name, "restarts.json")
        code, _out, launcher = self.run_fix(
            store,
            restarts_path=restarts,
            push_notice_state_path=notices,
            resume_worktree_of=lambda repo, number, title: "/wt/app-7",
            resume_git_run=ahead_run(2),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        ((key, message),) = launcher.messages
        self.assertEqual(key, ("app", 7))
        self.assertIn("2 local commits are not pushed", message)
        self.assertFalse(os.path.exists(restarts))

    def test_a_second_ahead_fix_counts_and_refreshes_the_marker(self):
        from tests.test_drive import stored
        from tests.test_drive_stuck import claimed

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        claimed(store, "app", 7)
        notices = os.path.join(self.tmp.name, "push-notices.json")
        restarts = os.path.join(self.tmp.name, "restarts.json")
        run = {
            "restarts_path": restarts,
            "push_notice_state_path": notices,
            "resume_worktree_of": lambda repo, number, title: "/wt/app-7",
            "resume_git_run": ahead_run(2),
            "live_units": frozenset(),
        }
        code, _out, launcher = self.run_fix(store, **run)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        ((key, first),) = launcher.messages
        self.assertIn("2 local commits are not pushed", first)
        self.assertFalse(os.path.exists(restarts))
        code, _out, launcher2 = self.run_fix(store, **run)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher2.calls), 1)
        ((key2, second),) = launcher2.messages
        self.assertEqual(key2, ("app", 7))
        # Back to the default findings line: the production launcher
        # fills `fix_message` when the pass hands it no message.
        self.assertIsNone(second)
        self.assertEqual(
            drivestate.load_push_notices(notices), {("app", 7): {"at": NOW, "ahead": 2}}
        )
        self.assertTrue(os.path.exists(restarts))
