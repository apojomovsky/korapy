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
from types import SimpleNamespace
from unittest import mock

from korapy import drive, units
from tests.test_drive import project_named, stored
from tests.test_drive_claims import FakeLauncher, drive_pass
from tests.test_forge import FakeForge, make_pr
from tests.test_tracker import FakeTracker, reading

REPO = "acme/app"
HEAD = "b" * 40
OLD_HEAD = "a" * 40


def basic_project():
    return project_named("blue", "korapy.policies:basic")


def open_pr_tracker(number=7, pr=9, labels=("ready",)):
    fake = FakeTracker([reading(repo=REPO, number=number, updated_at=1900.0, labels=list(labels))])
    fake.index[REPO] = {number: [reading(repo=REPO, number=pr, kind="pr", state="open")]}
    return fake


class CleanPrReviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-clean-pr-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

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

    def run_stub_pass(self, store, fake, forge, launcher, **fields):
        out, err = io.StringIO(), io.StringIO()
        values = {
            "plan": False,
            "found": [("blue", [(REPO, 7, "start")])],
            "policy_dir": self.policies,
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

    def test_a_finished_worker_entry_no_longer_blocks_a_clean_review(self):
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
        code, out, _ = self.run_clean_pass(
            store,
            open_pr_tracker(),
            forge,
            launcher,
            finished_for={(REPO, 7): ("drive-host-1-x", "worker", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_a_finished_reviewer_entry_still_blocks_a_clean_review(self):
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
        code, out, _ = self.run_clean_pass(
            store,
            open_pr_tracker(),
            forge,
            launcher,
            finished_for={(REPO, 7): ("drive-reviewer-1", "reviewer", "ok")},
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])

    def test_a_failing_or_pending_head_gets_no_clean_review(self):
        for checks in ("failing", "pending"):
            with self.subTest(checks_state=checks):
                store = stored(self.db, [(REPO, 7, "open")])
                self.addCleanup(store.close)
                forge = FakeForge(
                    pulls=[
                        make_pr(
                            repo=REPO,
                            number=9,
                            author="alice",
                            from_fork=False,
                            checks_state=checks,
                            head_sha=HEAD,
                        )
                    ],
                )
                launcher = FakeLauncher()
                code, out, _ = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
                self.assertEqual(code, 0)
                self.assertEqual(launcher.calls, [])

    def test_a_new_head_after_a_record_gets_reviewed_again(self):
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
            "commit": OLD_HEAD,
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
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_a_research_ticket_gets_no_clean_review(self):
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
        code, out, _ = self.run_clean_pass(
            store,
            open_pr_tracker(labels=("ready", "research")),
            forge,
            launcher,
        )
        self.assertEqual(code, 0)
        self.assertNotIn("review", [call[3] for call in launcher.calls])

    def test_a_stuck_ticket_with_a_clean_head_gets_a_reviewer(self):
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
        code, out, err = self.run_stub_pass(
            store,
            open_pr_tracker(labels=("ready", "needs-decision")),
            forge,
            launcher,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_a_stuck_ticket_with_failing_checks_gets_no_review_and_names_it(self):
        store = stored(self.db, [(REPO, 7, "open")])
        self.addCleanup(store.close)
        forge = FakeForge(
            pulls=[
                make_pr(
                    repo=REPO,
                    number=9,
                    author="alice",
                    from_fork=False,
                    checks_state="failing",
                    head_sha=HEAD,
                )
            ],
        )
        launcher = FakeLauncher()
        code, out, err = self.run_stub_pass(
            store,
            open_pr_tracker(labels=("ready", "needs-decision")),
            forge,
            launcher,
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("failing", err)

    def test_a_stuck_ticket_the_loop_did_not_start_gets_a_reviewer(self):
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
        code, out, _ = self.run_clean_pass(
            store,
            open_pr_tracker(labels=("ready", "needs-decision")),
            forge,
            launcher,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_a_held_ticket_gets_no_clean_review(self):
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
        code, out, err = self.run_stub_pass(
            store,
            open_pr_tracker(),
            forge,
            launcher,
            read_labels=lambda kind, repo, number: ["hold"] if kind == "issue" else [],
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("carries hold", err)

    def test_a_shut_quota_gate_gets_no_clean_review(self):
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
        quotas = {
            "blue": drive.QuotaSource(
                chains={"review": ["prov-a/model"]},
                stale_after=3600.0,
                low_pct=90.0,
                unknown_blocks=True,
            )
        }
        code, out, err = self.run_clean_pass(
            store, open_pr_tracker(), forge, launcher, quotas=quotas, ledger={}
        )
        self.assertEqual(code, 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("quota refuses", err)

    def test_a_launch_failure_releases_the_fresh_claim(self):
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
        launcher.errors[(REPO, 7)] = RuntimeError("no slot")
        code, out, err = self.run_clean_pass(store, open_pr_tracker(), forge, launcher)
        self.assertEqual(code, 0)
        self.assertEqual(len(launcher.calls), 1)
        self.assertIsNone(store.claim_of(REPO, 7))
        self.assertIn("review refused", err)


def clean_row(pr_numbers=(9,), **over):
    params = {
        "repo": REPO,
        "number": 7,
        "state": "open",
        "agent": "",
        "external": False,
        "labels": (),
        "title": "Title 7",
        "pulls": [SimpleNamespace(state="open", number=n) for n in pr_numbers],
    }
    params.update(over)
    return SimpleNamespace(**params)


class FakeStore:
    """Minimal claim seam: plays claim failures, records releases."""

    def __init__(self, claim_error=None):
        self.claim_error = claim_error
        self.releases = []

    def claim(self, repo, number, agent, host, now):
        if self.claim_error is not None:
            raise self.claim_error
        return SimpleNamespace(agent=agent, epoch=3)

    def release(self, repo, number, agent, epoch, now=None):
        self.releases.append((repo, number, agent, epoch))


class CleanPrReviewUnitTest(unittest.TestCase):
    def run_unit(self, row, forge_prs, **fields):
        forge = FakeForge(pulls=forge_prs)
        launcher = fields.pop("launcher", None) or FakeLauncher()
        store = fields.pop("store", None) or FakeStore()
        out, err = io.StringIO(), io.StringIO()
        values = {
            "rows_by_key": {(REPO, 7): row},
            "projects_for": {(REPO, 7): "blue"},
            "operators": {REPO: ["alice"]},
            "forge": forge,
            "launcher": launcher,
            "reviews": {},
            "finished": {},
            "store": store,
            "host": "host-1",
            "now": 2000.0,
            "out": out,
            "err": err,
        }
        values.update(fields)
        outcome = drive.run_clean_pr_reviews(**values)
        return outcome, launcher, store, forge, out.getvalue(), err.getvalue()

    def test_a_closed_forge_pull_is_not_reviewed(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice", state="closed")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 1)
        self.assertEqual(launcher.calls, [])

    def test_two_open_pulls_spend_no_forge_read(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(pr_numbers=(9, 10)),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])

    def test_an_externally_owned_row_spends_no_forge_read(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(external=True),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])

    def test_a_missing_author_is_never_reviewed(self):
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])

    def test_the_cap_stops_before_any_forge_read(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            forge_max_calls=0,
        )
        self.assertTrue(outcome["limited"])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])

    def test_a_claim_failure_skips_without_a_release(self):
        store = FakeStore(claim_error=RuntimeError("store locked"))
        outcome, launcher, store, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            store=store,
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(store.releases, [])
        self.assertIn("claim refused", err)

    def test_a_launch_failure_releases_the_fresh_claim(self):
        launcher = FakeLauncher()
        launcher.errors[(REPO, 7)] = RuntimeError("no slot")
        outcome, launcher, store, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            launcher=launcher,
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(len(store.releases), 1)
        self.assertIn("review refused", err)

    def test_a_finished_reviewer_still_skips_without_a_record(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            finished={(REPO, 7): ("drive-reviewer-1", "reviewer", "ok")},
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(launcher.calls, [])

    def test_a_finished_worker_no_longer_skips(self):
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            finished={(REPO, 7): ("drive-host-1-x", "worker", "ok")},
        )
        self.assertEqual(outcome["started"], [(REPO, 7)])
        self.assertEqual(len(launcher.calls), 1)

    def test_a_hold_on_the_linked_pull_refuses(self):
        outcome, launcher, _, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            read_labels=lambda kind, repo, number: ["hold"] if kind == "pr" else [],
            hold_label="hold",
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("carries hold", err)

    def test_without_the_seam_only_the_ticket_labels_judge(self):
        outcome, launcher, _, _, _, err = self.run_unit(
            clean_row(labels=["hold"]),
            [make_pr(repo=REPO, number=9, author="alice")],
            hold_label="hold",
        )
        self.assertEqual(outcome["started"], [])
        self.assertIn("carries hold", err)
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            hold_label="hold",
        )
        self.assertEqual(outcome["started"], [(REPO, 7)])

    def test_a_stuck_row_with_a_clean_head_gets_a_reviewer(self):
        outcome, launcher, _, forge, _, _ = self.run_unit(
            clean_row(labels=["needs-decision"]),
            [make_pr(repo=REPO, number=9, author="alice", head_sha=HEAD)],
        )
        self.assertEqual(outcome["started"], [(REPO, 7)])
        self.assertEqual(outcome["forge_calls"], 1)
        self.assertEqual(len(launcher.calls), 1)
        self.assertEqual(launcher.calls[0][3], "review")

    def test_a_stuck_row_with_failing_checks_names_the_checks(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(labels=["needs-decision"]),
            [make_pr(repo=REPO, number=9, author="alice", checks_state="failing")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 1)
        self.assertEqual(launcher.calls, [])
        self.assertIn("failing", err)

    def test_a_stuck_row_with_two_pulls_spends_no_forge_read(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(labels=["needs-decision"], pr_numbers=(9, 10)),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("2 open linked pulls", err)

    def test_a_row_with_no_pull_stays_silent(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(pr_numbers=()),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])
        self.assertEqual(err, "")

    def test_a_claimed_row_names_its_holder(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(agent="drive-host-1-x"),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(launcher.calls, [])
        self.assertIn("drive-host-1-x", err)

    def test_a_stuck_row_with_a_live_worker_names_its_holder(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(agent="drive-host-1-x", labels=["needs-decision"]),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("drive-host-1-x", err)

    def test_an_already_reviewed_head_names_the_record(self):
        record = {
            "repo": "app",
            "number": 7,
            "commit": HEAD,
            "reviewer": "drive-reviewer-1",
            "author": "alice",
            "verdict": "approve",
            "findings": [],
        }
        outcome, launcher, _, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice", head_sha=HEAD)],
            reviews={(REPO, 7): record},
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("already reviewed", err)

    def test_an_empty_diff_gets_no_review(self):
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice", head_sha=HEAD, base_sha=HEAD)],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])

    def test_a_missing_base_gets_no_review(self):
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice", head_sha=HEAD, base_sha="")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])

    def test_a_per_project_hold_label_refuses(self):
        prs = [make_pr(repo=REPO, number=9, author="alice")]
        read = lambda kind, repo, number: ["frozen"] if kind == "pr" else []
        outcome, launcher, _, _, _, err = self.run_unit(
            clean_row(),
            prs,
            read_labels=read,
            hold_label="hold",
            hold_labels={"blue": "frozen"},
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("frozen", err)
        outcome, launcher, _, _, _, _ = self.run_unit(
            clean_row(),
            prs,
            read_labels=read,
            hold_label="hold",
        )
        self.assertEqual(outcome["started"], [(REPO, 7)])

    def test_a_hold_disagreement_project_gets_no_review(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            hold_disagreements={"blue": ["hold-a", "hold-b"]},
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("conflicting", err)

    def test_a_held_worktree_gets_no_review(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            held_worktrees={(REPO, 7): "other-launcher-unit"},
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("holds the worktree", err)

    def test_an_unreachable_launch_reports_blocked(self):
        launcher = FakeLauncher()
        launcher.errors[(REPO, 7)] = units.Unreachable("manager down")
        outcome, launcher, store, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            launcher=launcher,
        )
        self.assertEqual(outcome["started"], [])
        self.assertTrue(outcome["blocked"])
        self.assertEqual(len(store.releases), 1)
        self.assertIn("review refused", err)

    def test_a_lost_race_keeps_the_fresh_claim(self):
        launcher = FakeLauncher()
        launcher.errors[(REPO, 7)] = units.UnitExists("already live")
        outcome, launcher, store, _, _, err = self.run_unit(
            clean_row(),
            [make_pr(repo=REPO, number=9, author="alice")],
            launcher=launcher,
        )
        self.assertEqual(outcome["started"], [])
        self.assertFalse(outcome["blocked"])
        self.assertEqual(store.releases, [])
        self.assertIn("race lost", err)

    def test_the_pass_decides_through_clean_pr_review_due(self):
        with mock.patch.object(
            drive, "clean_pr_review_due", wraps=drive.clean_pr_review_due
        ) as due:
            outcome, launcher, _, forge, _, _ = self.run_unit(
                clean_row(),
                [make_pr(repo=REPO, number=9, author="alice")],
            )
        self.assertEqual(outcome["started"], [(REPO, 7)])
        self.assertTrue(due.call_count, "run_clean_pr_reviews never consulted clean_pr_review_due")

    def test_due_agrees_with_holdup(self):
        pr = make_pr(repo=REPO, number=9, author="alice")
        rows = [
            clean_row(),
            clean_row(labels=["needs-decision"]),
            clean_row(agent="drive-host-1-x"),
            clean_row(labels=["research"]),
            clean_row(pr_numbers=(9, 10)),
            clean_row(pr_numbers=()),
        ]
        for row in rows:
            with self.subTest(labels=row.labels, pulls=len(row.pulls)):
                due = drive.clean_pr_review_due(row, pr, operators=["alice"], record=None)
                holdup = drive.clean_pr_review_holdup(row, pr, operators=["alice"], record=None)
                self.assertEqual(due, holdup is None)

    def test_a_stuck_row_with_no_open_pull_names_the_shape(self):
        outcome, launcher, _, forge, _, err = self.run_unit(
            clean_row(pr_numbers=(), labels=["needs-decision"]),
            [make_pr(repo=REPO, number=9, author="alice")],
        )
        self.assertEqual(outcome["started"], [])
        self.assertEqual(outcome["forge_calls"], 0)
        self.assertEqual(forge.requested, [])
        self.assertEqual(launcher.calls, [])
        self.assertIn("0 open linked pulls", err)


if __name__ == "__main__":
    unittest.main()
