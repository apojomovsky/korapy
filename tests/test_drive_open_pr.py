"""A finished worker with an open pull request: review, never restart.

The loop's whole point is worker, reviewer, record, then merge. A
worker that finishes with its pull request open must hand over to a
reviewer on the next pass: the pass requests the row, the gate turns
the request into a review takeover, and no fresh start ever launches
on it. When the claim is already gone, a finished worker behind the
row still hands to a reviewer; with none, or with several open pulls,
the row gates as refused (never a fresh start). An approving review
record with green checks reaches the merge step.

Fakes only: a temporary board store, the ready-made basic policy, an
in-memory tracker double for the pulls listing, a recording launcher,
an in-memory forge, and review records through the review-reader
seam. No `gh`, no systemd, no network, no real state dir.
"""

import io
import os
import tempfile
import unittest
from unittest import mock

from korapy import drive, drivehub, launch, reviewrecord
from tests.test_drive import project_named, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_forge import FakeForge, make_pr
from tests.test_reviewrecord import prove_reviewer
from tests.test_tracker import FakeTracker, reading

NOW = 2000.0
REPO = "acme/app"
WORKER = "drive-testworker-7"
REVIEWER = "drive-testreviewer-7"
HEAD = "b" * 40


def basic_project():
    """The registered project on the ready-made basic policy."""
    return project_named("blue", "korapy.policies:basic")


def open_pr_tracker(number=7, pr=9):
    """A tracker double with one open issue and one open pull on it."""
    fake = FakeTracker([reading(repo=REPO, number=number, updated_at=1900.0)])
    fake.index[REPO] = {number: [reading(repo=REPO, number=pr, kind="pr", state="open")]}
    return fake


def two_open_prs_tracker():
    """A tracker double with one open issue and two open pulls on it."""
    fake = open_pr_tracker()
    fake.index[REPO][7].append(reading(repo=REPO, number=11, kind="pr", state="open"))
    return fake


def approving_record(number=7, head=HEAD):
    """An approving review record naming the finished worker as author."""
    return {
        "repo": "app",
        "number": number,
        "commit": head,
        "reviewer": REVIEWER,
        "author": WORKER,
        "verdict": "approve",
        "findings": [],
    }


class FinishedWorkerOpenPrTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-open-pr-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.sessions = os.path.join(self.tmp.name, "sessions")
        os.environ["KORAPY_SESSIONS"] = self.sessions
        os.environ["KORAPY_STATE"] = os.path.join(self.tmp.name, "state")
        os.environ["KORAPY_CONFIG"] = os.path.join(self.tmp.name, "config")

    def run_open_pr(self, store, fake, launcher, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": False,
            "found": [basic_project()],
            "fake_tracker": fake,
            "index_for": drive.pulls_index_for(lambda repo: fake),
            "launcher": launcher,
            "stale_after": 10**12,
        }
        values.update(fields)
        code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), err.getvalue()

    def test_finished_worker_with_open_pr_gets_a_review_row_and_no_start_row(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        store.claim(REPO, 7, WORKER, "host-1", now=NOW - 10.0)
        launcher = FakeLauncher()
        code, out, _ = self.run_open_pr(
            store,
            open_pr_tracker(),
            launcher,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        project, repo, number, kind, _agent, _title, author = launcher.calls[0]
        self.assertEqual((project, repo, number, kind, author), ("blue", REPO, 7, "review", WORKER))
        self.assertIn("reviewer takes over", out)
        self.assertNotIn("fresh start", out)
        self.assertIn("pulls calls 1", out)

    def test_released_finished_worker_with_open_pr_gets_a_review(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        fake = open_pr_tracker()
        code, out, _ = self.run_open_pr(
            store, fake, launcher, finished_for={(REPO, 7): (WORKER, "worker", "ok")}
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        project, repo, number, kind, agent, _title, author = launcher.calls[0]
        self.assertEqual((project, repo, number, kind, author), ("blue", REPO, 7, "review", WORKER))
        claim = store.claim_of(REPO, 7)
        assert claim is not None
        self.assertEqual(claim.agent, agent)
        self.assertNotIn("fresh start", out)
        # The routing spends no call: one listing, as for a refused row.
        self.assertIn("pulls calls 1", out)
        self.assertEqual([call[0] for call in fake.calls].count("pulls_index"), 1)

    def test_plan_routes_the_released_finished_worker_like_the_pass(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        code, out, _ = self.run_open_pr(
            store,
            open_pr_tracker(),
            FakeLauncher(),
            plan=True,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertIn(f"worker `{WORKER}` finished with pull #9 open", out)
        self.assertIsNone(store.claim_of(REPO, 7))

    def test_released_claim_with_no_finished_worker_is_refused(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        launcher = FakeLauncher()
        code, out, _ = self.run_open_pr(store, open_pr_tracker(), launcher, finished_for={})
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("pull #9 is open, not a fresh start", out)
        self.assertNotIn("unclaimed, fresh start", out)
        self.assertIn("pulls calls 1", out)

    def test_two_open_pulls_launch_nothing_and_are_both_named(self):
        for finished in ({}, {(REPO, 7): (WORKER, "worker", "ok")}):
            with self.subTest(finished=finished):
                store = stored(self.db, [(REPO, 7, "open")])
                self.addCleanup(store.close)
                launcher = FakeLauncher()
                code, out, _ = self.run_open_pr(
                    store, two_open_prs_tracker(), launcher, finished_for=finished
                )
                self.assertEqual(code, 0)
                self.assertEqual(launcher.calls, [])
                self.assertIn("pulls #9, #11 are open, not a fresh start", out)
                self.assertIsNone(store.claim_of(REPO, 7))

    def run_released_worker_pass(self, pulls):
        """One pass over a released finished worker with these linked pulls."""
        path = os.path.join(tempfile.mkdtemp(dir=self.tmp.name), "board.sqlite")
        store = stored(path, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        fake = open_pr_tracker()
        fake.index[REPO][7] = [reading(repo=REPO, kind="pr", **pull) for pull in pulls]
        launcher = FakeLauncher()
        code, out, _ = self.run_open_pr(
            store,
            fake,
            launcher,
            finished_for={(REPO, 7): (WORKER, "worker", "ok")},
            operators={REPO: ["alice"]},
        )
        self.assertEqual(code, 0)
        # The author and the fork flag ride the one listing.
        self.assertIn("pulls calls 1", out)
        self.assertEqual([call[0] for call in fake.calls].count("pulls_index"), 1)
        # Only the ticket itself is ever re-read, never a pull.
        self.assertLessEqual({call[2] for call in fake.calls if call[0] == "item"}, {7})
        return [call[3] for call in launcher.calls], out

    def test_an_outside_pull_never_routes_to_review(self):
        cases = {
            "is from a fork": {"author": "stranger", "from_fork": True},
            "is from a fork, never": {"author": "alice", "from_fork": True},
            "author `stranger` is outside the maintainers": {"author": "stranger"},
            "author `unknown` is outside the maintainers": {"author": ""},
        }
        for reason, pull in cases.items():
            with self.subTest(pull=pull):
                kinds, out = self.run_released_worker_pass([{"number": 9, **pull}])
                self.assertEqual(kinds, [])
                self.assertIn(f"pull #9 {reason}", out)
                self.assertIn("not a fresh start", out)

    def test_a_maintainer_pull_still_routes_to_review(self):
        kinds, _ = self.run_released_worker_pass([{"number": 9, "author": "Alice"}])
        self.assertEqual(kinds, ["review"])

    def test_a_mixed_list_routes_only_on_the_open_maintainer_pull(self):
        ours = {"number": 9, "author": "alice"}
        fork = {"number": 11, "author": "stranger", "from_fork": True}
        kinds, out = self.run_released_worker_pass([ours, fork])
        self.assertEqual(kinds, [])
        self.assertIn("pulls #9, #11 are open", out)
        kinds, _ = self.run_released_worker_pass([{**fork, "state": "closed"}, ours])
        self.assertEqual(kinds, ["review"])
        kinds, _ = self.run_released_worker_pass([{**ours, "state": "closed"}, fork])
        self.assertEqual(kinds, [])

    def test_an_open_pull_in_another_repo_routes_nothing_to_review(self):
        # The same ticket number carries an open pull in another repo:
        # this ticket has none, so its own row gates as before.
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        fake = open_pr_tracker()
        fake.index["acme/lib"] = fake.index.pop(REPO)
        launcher = FakeLauncher()
        code, _, _ = self.run_open_pr(
            store, fake, launcher, finished_for={(REPO, 7): (WORKER, "worker", "ok")}
        )
        self.assertEqual(code, 0)
        self.assertEqual([call[3] for call in launcher.calls], ["start"])

    def test_a_refused_routed_review_is_not_tried_twice_in_one_pass(self):
        # The clean review path sees the same row right after: a second
        # launch in the pass would only bypass the refusal backoff.
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(repo=REPO, number=9, author="alice", checks_state="passing", head_sha=HEAD)
            ]
        )
        launcher = FakeLauncher()
        # A slot refusal skips as `waiting`, any other failure as `launch`.
        for problem in (launch.CapFull("no slot"), RuntimeError("broken")):
            with self.subTest(problem=problem):
                launcher.calls.clear()
                launcher.errors[(REPO, 7)] = problem
                code, _, _ = self.run_open_pr(
                    store,
                    open_pr_tracker(),
                    launcher,
                    finished_for={(REPO, 7): (WORKER, "worker", "ok")},
                    forge=forge,
                    operators={REPO: ["alice"]},
                )
                self.assertEqual(code, 0)
                self.assertEqual(len(launcher.calls), 1)
                self.assertIsNone(store.claim_of(REPO, 7))

    def test_plan_with_open_pr_refuses_never_a_fresh_start(self):
        # Ticket 2305: the plan view applies the same open-pull check
        # as the real pass through the same pulls index, so it skips
        # instead of printing a fresh start with "pulls calls 0".
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[basic_project()],
            fake_tracker=open_pr_tracker(),
        )
        self.assertEqual(code, 0)
        self.assertIn("pull #9 is open, not a fresh start", out.getvalue())
        self.assertNotIn("unclaimed, fresh start", out.getvalue())
        self.assertNotIn("pulls calls 0", out.getvalue())
        self.assertIn("pulls calls 1", out.getvalue())

    def test_plan_and_claiming_agree_on_skipping_open_pr(self):
        # Ticket 2305: one ticket with an open pull request gates as
        # skipped in both the plan view and the claiming pass.
        plan_store = stored(os.path.join(self.tmp.name, "plan.sqlite"), [(REPO, 7, "open")])
        self.addCleanup(plan_store.close)
        fake = open_pr_tracker()
        out, err = io.StringIO(), io.StringIO()
        code = drive_pass(
            plan_store,
            self.lock,
            out,
            err,
            plan=True,
            found=[basic_project()],
            index_for=drive.pulls_index_for(lambda repo: fake),
        )
        plan_text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("pull #9 is open, not a fresh start", plan_text)
        self.assertNotIn("unclaimed, fresh start", plan_text)
        self.assertNotIn("pulls calls 0", plan_text)
        self.assertIn("pulls calls 1", plan_text)

        claim_store = stored(os.path.join(self.tmp.name, "claim.sqlite"), [(REPO, 7, "open")])
        self.addCleanup(claim_store.close)
        launcher = FakeLauncher()
        code, real_text, _ = self.run_open_pr(claim_store, fake, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("pull #9 is open, not a fresh start", real_text)
        self.assertNotIn("unclaimed, fresh start", real_text)

    def test_approving_record_with_green_checks_reaches_the_merge(self):
        # Whether the newest finished entry is the reviewer or still
        # the released worker, the record decides: merge, no review.
        for finished in ((REVIEWER, "reviewer", "ok"), (WORKER, "worker", "ok")):
            with self.subTest(finished=finished):
                self.check_approving_record_merges(finished)

    def check_approving_record_merges(self, finished):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        reviewrecord.write_record(
            "app",
            7,
            HEAD,
            reviewer=REVIEWER,
            author=WORKER,
            verdict="approve",
            findings=[],
            session=prove_reviewer("app", 7, REVIEWER, self.sessions),
            sessions_root=self.sessions,
        )
        record = approving_record()
        fake = open_pr_tracker()
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    base_sha="a" * 40,
                    head_sha=HEAD,
                    body="Closes #7",
                )
            ],
            files={(REPO, 9): ("tests/test_x.py",)},
        )
        launcher = FakeLauncher()
        code, out, _ = self.run_open_pr(
            store,
            fake,
            launcher,
            finished_for={(REPO, 7): finished},
            review_reader=lambda repo, number: dict(record),
            merge_run=lambda candidate: drivehub.merge_candidate_run(candidate, forge),
            merge_auto=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertEqual(forge.calls, [("merge", REPO, 9, HEAD, "squash")])
        self.assertIn("merge-ready", out)
        self.assertIn("pulls calls 1", out)


if __name__ == "__main__":
    unittest.main()
