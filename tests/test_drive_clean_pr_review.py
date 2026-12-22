"""A clean pull request the loop did not start still gets a reviewer.

The pipeline dispatches a reviewer only for pull requests its own loop
started. A pull request opened by another route with green checks and no
review record at its current head never gets a reviewer, so the merge
gate refuses it for the missing approval. Fakes only: a temporary board
store, the ready-made basic policy, an in-memory tracker double for the
pulls listing, an in-memory forge for the pull read, and a recording
launcher. No `gh`, no systemd, no network, no real state dir.
"""

import io
import os
import tempfile
import unittest

from korapy import drive
from tests.test_drive import project_named, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_forge import FakeForge, make_pr
from tests.test_tracker import FakeTracker, reading

REPO = "acme/app"
HEAD = "b" * 40


def basic_project():
    return project_named("blue", "korapy.policies:basic")


def open_pr_tracker(number=7, pr=9):
    fake = FakeTracker([reading(repo=REPO, number=number, updated_at=1900.0)])
    fake.index[REPO] = {number: [reading(repo=REPO, number=pr, kind="pr", state="open")]}
    return fake


class CleanPrReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-clean-pr-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")

    def run_clean_pass(self, store, fake, forge, launcher, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": False,
            "found": [basic_project()],
            "fake_tracker": fake,
            "index_for": drive.pulls_index_for(lambda repo: fake),
            "launcher": launcher,
            "forge": forge,
            "operators": {REPO: ["alice"]},
            "stale_after": 10**12,
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), err.getvalue()

    def test_a_clean_pr_the_loop_did_not_start_gets_a_reviewer(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="alice",
                    from_fork=False,
                    checks_state="passing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        code, out, _ = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        project, repo, number, kind, _agent, _title, author = launcher.calls[0]
        self.assertEqual((project, repo, number, kind), ("blue", REPO, 7, "review"))
        self.assertEqual(author, "alice")

    def test_a_mixed_case_maintainer_author_still_gets_a_reviewer(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="Alice",
                    from_fork=False,
                    checks_state="passing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        code, out, _ = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_an_outside_author_never_gets_a_reviewer(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="mallory",
                    from_fork=False,
                    checks_state="passing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        code, out, _ = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])

    def test_a_fork_pr_never_gets_a_reviewer(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="alice",
                    from_fork=True,
                    checks_state="passing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        code, out, _ = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])

    def test_an_already_reviewed_head_is_not_reviewed_again(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="alice",
                    from_fork=False,
                    checks_state="passing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        record = {
            "repo": "app",
            "number": 7,
            "commit": HEAD,
            "reviewer": "drive-reviewer-1",
            "author": "alice",
            "verdict": "approve",
            "findings": [],
        }
        code, out, _ = self.run_clean_pass(
            store,
            open_pr_tracker(),
            forge,
            launcher,
            review_reader=lambda repo, number: dict(record),
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])


if __name__ == "__main__":
    unittest.main()
