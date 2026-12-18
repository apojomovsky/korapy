"""No-checks merge repair: resume the worker to merge the base branch.

A pull request GitHub cannot merge cleanly (a conflict, or a merge
state it has not computed) runs no workflows at all, so the loop
reads it as CI pending forever. After the grace period the loop
resumes the ticket's worker with a merge note instead of waiting.
Fakes only: plain rows, an injected PR-info map, a fake resume seam.
No `gh`, no systemd, no network, no real state dir.
"""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import drive
from korapy import forge as forgeiface
from korapy import launch
from korapy.eligibility import LinkedPull, TicketRow
from korapy.github import forge as ghforge
from tests.test_drive import stored
from tests.test_drive_claims import drive_pass
from tests.test_tracker import FakeTracker


REPO = "acme/app"
NOW = 100000.0
GRACE = 1200


def row(number=7, holder="drive-abc-7", updated_at=0.0):
    pulls = (LinkedPull(number=11, state="open", updated_at=updated_at),)
    return TicketRow(repo=REPO, number=number, state="open", agent=holder, pulls=pulls)


class NoChecksMergeDueTest(unittest.TestCase):
    def test_dirty_with_no_checks_is_due(self):
        self.assertTrue(drive.no_checks_merge_due(0, "dirty", GRACE + 1, True, grace_s=GRACE))

    def test_behind_with_no_checks_is_due(self):
        self.assertTrue(drive.no_checks_merge_due(0, "behind", GRACE + 1, True, grace_s=GRACE))

    def test_unknown_with_no_checks_is_due(self):
        self.assertTrue(drive.no_checks_merge_due(0, "unknown", GRACE + 1, True, grace_s=GRACE))

    def test_inside_grace_is_not_due(self):
        self.assertFalse(drive.no_checks_merge_due(0, "dirty", GRACE - 1, True, grace_s=GRACE))

    def test_checks_present_is_not_due(self):
        self.assertFalse(drive.no_checks_merge_due(3, "dirty", GRACE + 1, True, grace_s=GRACE))

    def test_no_live_worker_is_not_due(self):
        self.assertFalse(drive.no_checks_merge_due(0, "dirty", GRACE + 1, False, grace_s=GRACE))

    def test_clean_is_not_due(self):
        self.assertFalse(drive.no_checks_merge_due(0, "clean", GRACE + 1, True, grace_s=GRACE))

    def test_zero_grace_disables(self):
        self.assertFalse(drive.no_checks_merge_due(0, "dirty", 10**9, True, grace_s=0))

    def test_bad_inputs_fail_closed(self):
        self.assertFalse(drive.no_checks_merge_due(None, "dirty", GRACE + 1, True, grace_s=GRACE))
        self.assertFalse(drive.no_checks_merge_due(0, "bogus", GRACE + 1, True, grace_s=GRACE))
        self.assertFalse(drive.no_checks_merge_due(0, "dirty", None, True, grace_s=GRACE))

    def test_message_names_merge_and_never_rebase(self):
        text = drive.no_checks_merge_message(REPO, 7)
        self.assertIn("merge the base branch", text)
        self.assertIn("never rebase", text.lower())
        self.assertIn("both sides", text)
        self.assertIn("push", text)


class NoChecksCandidatesTest(unittest.TestCase):
    def test_due_row_lists_its_pull(self):
        rows = [row(number=7, updated_at=NOW - GRACE - 10)]
        pr_info = {(REPO, 11): (0, "dirty", NOW - GRACE - 10)}
        due = drive.no_checks_candidates(rows, pr_info, {(REPO, 7)}, NOW, grace_s=GRACE)
        self.assertEqual([(REPO, 7, "drive-abc-7", 11)], due)

    def test_new_head_resets_grace(self):
        rows = [row(number=7, updated_at=NOW - 10)]
        pr_info = {(REPO, 11): (0, "dirty", NOW - 10)}
        due = drive.no_checks_candidates(rows, pr_info, {(REPO, 7)}, NOW, grace_s=GRACE)
        self.assertEqual([], due)

    def test_checks_present_lists_nothing(self):
        rows = [row(number=7, updated_at=NOW - GRACE - 10)]
        pr_info = {(REPO, 11): (4, "dirty", NOW - GRACE - 10)}
        due = drive.no_checks_candidates(rows, pr_info, {(REPO, 7)}, NOW, grace_s=GRACE)
        self.assertEqual([], due)

    def test_no_live_worker_lists_nothing(self):
        rows = [row(number=7, updated_at=NOW - GRACE - 10)]
        pr_info = {(REPO, 11): (0, "dirty", NOW - GRACE - 10)}
        due = drive.no_checks_candidates(rows, pr_info, set(), NOW, grace_s=GRACE)
        self.assertEqual([], due)

    def test_zero_grace_lists_nothing(self):
        rows = [row(number=7, updated_at=NOW - GRACE - 10)]
        pr_info = {(REPO, 11): (0, "dirty", NOW - GRACE - 10)}
        due = drive.no_checks_candidates(rows, pr_info, {(REPO, 7)}, NOW, grace_s=0)
        self.assertEqual([], due)


HEAD_SHA = "a" * 40
BASE_SHA = "b" * 40


def pr_payload(number=11, **overrides):
    payload = {
        "number": number,
        "state": "open",
        "merged": False,
        "merged_at": None,
        "mergeable_state": "dirty",
        "merge_commit_sha": None,
        "user": {"login": "author-1"},
        "labels": [],
        "body": "",
        "created_at": None,
        "base": {
            "ref": "master",
            "sha": BASE_SHA,
            "repo": {"full_name": REPO},
        },
        "head": {
            "ref": "feat/7-x",
            "sha": HEAD_SHA,
            "repo": {"full_name": REPO},
        },
    }
    payload.update(overrides)
    return payload


class FakeGhRun:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args):
        self.calls.append(list(args))
        assert args[:1] == ["api"]
        answer = self.responses[args[1]]
        if isinstance(answer, Exception):
            raise answer
        return json.dumps(answer)


class ForgeNoChecksTest(unittest.TestCase):
    def fetch_pr(self, mergeable_state):
        run = FakeGhRun({f"repos/{REPO}/pulls/11": pr_payload(mergeable_state=mergeable_state)})
        return ghforge.GithubForge(run).pull_request(REPO, 11)

    def test_merge_state_dirty(self):
        self.assertEqual(self.fetch_pr("dirty").merge_state, "dirty")

    def test_merge_state_behind(self):
        self.assertEqual(self.fetch_pr("behind").merge_state, "behind")

    def test_merge_state_unknown(self):
        self.assertEqual(self.fetch_pr("unknown").merge_state, "unknown")

    def total(self, status_payload, runs_payload):
        run = FakeGhRun(
            {
                f"repos/{REPO}/commits/{HEAD_SHA}/status": status_payload,
                f"repos/{REPO}/commits/{HEAD_SHA}/check-runs?per_page=100&page=1": runs_payload,
            }
        )
        return ghforge.GithubForge(run).total_checks(REPO, HEAD_SHA)

    def test_total_checks_zero(self):
        total = self.total(
            {"state": "success", "statuses": [], "total_count": 0},
            {"check_runs": []},
        )
        self.assertEqual(total, 0)

    def test_total_checks_counts_statuses_and_runs(self):
        total = self.total(
            {
                "state": "success",
                "statuses": [{"state": "success"}, {"state": "success"}],
                "total_count": 2,
            },
            {"check_runs": [{"status": "completed"}, {"status": "queued"}]},
        )
        self.assertEqual(total, 4)

    def test_total_checks_malformed_fails_closed(self):
        with self.assertRaises(forgeiface.ForgeError):
            self.total({"state": "success"}, {"check_runs": []})

    def total_paged(self, status_payload, pages):
        responses = {f"repos/{REPO}/commits/{HEAD_SHA}/status": status_payload}
        for page, runs_payload in enumerate(pages, start=1):
            responses[f"repos/{REPO}/commits/{HEAD_SHA}/check-runs?per_page=100&page={page}"] = (
                runs_payload
            )
        run = FakeGhRun(responses)
        return ghforge.GithubForge(run).total_checks(REPO, HEAD_SHA)

    def test_total_checks_continues_past_a_full_page(self):
        total = self.total_paged(
            {"state": "success", "statuses": [], "total_count": 0},
            [
                {"check_runs": [{"status": "completed"}] * 100},
                {"check_runs": [{"status": "completed"}] * 3},
            ],
        )
        self.assertEqual(total, 103)

    def test_total_checks_counts_statuses_across_pages(self):
        total = self.total_paged(
            {"state": "success", "statuses": [{"state": "success"}], "total_count": 1},
            [
                {"check_runs": [{"status": "completed"}] * 100},
                {"check_runs": []},
            ],
        )
        self.assertEqual(total, 101)

    def test_total_checks_malformed_second_page_fails_closed(self):
        with self.assertRaises(forgeiface.ForgeError):
            self.total_paged(
                {"state": "success", "statuses": [], "total_count": 0},
                [
                    {"check_runs": [{"status": "completed"}] * 100},
                    {"check_runs": "not-a-list"},
                ],
            )


class RunNoChecksRepairTest(unittest.TestCase):
    def make_row(self, updated_at):
        pulls = (LinkedPull(number=11, state="open", updated_at=updated_at),)
        return TicketRow(
            repo=REPO, number=7, state="open", agent="drive-abc-7", pulls=pulls, title="t"
        )

    def test_repairs_through_launcher(self):
        row = self.make_row(NOW - GRACE - 10)
        pr = forgeiface.PullRequest(
            repo=REPO,
            number=11,
            state="open",
            base_ref="master",
            base_sha=BASE_SHA,
            head_ref="feat/7-x",
            head_sha=HEAD_SHA,
            author="a",
            from_fork=False,
            labels=(),
            checks_state="failing",
            merge_sha=None,
            merge_state="dirty",
        )

        class FakeForge:
            def pull_request(self, repo, number):
                return pr

            def total_checks(self, repo, sha):
                return 0

        seen = []

        def launcher(project, repo, number, kind, holder, title, *, now, message, idle=()):
            seen.append((project, repo, number, kind, holder, message))
            return ("unit-1", "")

        events = []
        result = drive.run_no_checks_repair(
            rows_by_key={(REPO, 7): row},
            projects_for={(REPO, 7): "blue"},
            live_units={(REPO, 7)},
            forge=FakeForge(),
            launcher=launcher,
            now=NOW,
            grace_s=GRACE,
            worker_resumes={},
            events=events,
        )
        self.assertEqual(result["resumed"], [(REPO, 7)])
        self.assertEqual(result["forge_calls"], 2)
        recorded = result["worker_resumes"].get((REPO, 7))
        self.assertEqual(recorded["agent"], "drive-abc-7")
        self.assertEqual(recorded["count"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(seen[0][3], "resume")
        self.assertIn("merge the base branch", seen[0][5])

    def test_boundary_age_is_due(self):
        row = self.make_row(NOW - GRACE)
        pr = forgeiface.PullRequest(
            repo=REPO,
            number=11,
            state="open",
            base_ref="master",
            base_sha=BASE_SHA,
            head_ref="feat/7-x",
            head_sha=HEAD_SHA,
            author="a",
            from_fork=False,
            labels=(),
            checks_state="pending",
            merge_sha=None,
            merge_state="UNKNOWN",
        )

        class FakeForge:
            def pull_request(self, repo, number):
                return pr

            def total_checks(self, repo, sha):
                return 0

        result = drive.run_no_checks_repair(
            rows_by_key={(REPO, 7): row},
            projects_for={(REPO, 7): "blue"},
            live_units={(REPO, 7)},
            forge=FakeForge(),
            launcher=lambda *args, **kwargs: ("unit-1", ""),
            now=NOW,
            grace_s=GRACE,
            worker_resumes={},
        )
        self.assertEqual(result["resumed"], [(REPO, 7)])

    def test_closed_row_two_pulls_and_forge_errors_skip(self):
        closed = TicketRow(
            repo=REPO,
            number=8,
            state="closed",
            agent="drive-abc-8",
            pulls=(LinkedPull(number=12, state="open", updated_at=NOW - GRACE - 10),),
            title="t",
        )
        two = TicketRow(
            repo=REPO,
            number=9,
            state="open",
            agent="drive-abc-9",
            pulls=(
                LinkedPull(number=13, state="open", updated_at=NOW - GRACE - 10),
                LinkedPull(number=14, state="open", updated_at=NOW - GRACE - 10),
            ),
            title="t",
        )
        errored = self.make_row(NOW - GRACE - 10)

        class ExplodingForge:
            def pull_request(self, repo, number):
                raise forgeiface.ForgeError("unreachable")

            def total_checks(self, repo, sha):  # pragma: no cover
                raise AssertionError("must not read checks")

        class NoTotalForge:
            def pull_request(self, repo, number):
                return forgeiface.PullRequest(
                    repo=repo,
                    number=number,
                    state="open",
                    base_ref="master",
                    base_sha=BASE_SHA,
                    head_ref="feat/7-x",
                    head_sha=HEAD_SHA,
                    author="a",
                    from_fork=False,
                    labels=(),
                    checks_state="failing",
                    merge_sha=None,
                    merge_state="dirty",
                )

        def launcher(*args, **kwargs):  # pragma: no cover
            raise AssertionError("must not resume")

        for rows, forge in (
            ({(REPO, 8): closed}, ExplodingForge()),
            ({(REPO, 9): two}, ExplodingForge()),
            ({(REPO, 7): errored}, ExplodingForge()),
            ({(REPO, 7): errored}, NoTotalForge()),
        ):
            with self.subTest(rows=sorted(rows)):
                result = drive.run_no_checks_repair(
                    rows_by_key=rows,
                    projects_for=dict.fromkeys(rows, "blue"),
                    live_units={(REPO, 7), (REPO, 8), (REPO, 9)},
                    forge=forge,
                    launcher=launcher,
                    now=NOW,
                    grace_s=GRACE,
                    worker_resumes={},
                )
                self.assertEqual(result["resumed"], [])
                self.assertEqual(result["refused"], [])
                self.assertEqual(result["worker_resumes"], {})

    def test_zero_grace_spends_no_forge_call(self):
        row = self.make_row(NOW - GRACE - 10)

        class ExplodingForge:
            def pull_request(self, repo, number):  # pragma: no cover
                raise AssertionError("must not read the forge")

            def total_checks(self, repo, sha):  # pragma: no cover
                raise AssertionError("must not read the forge")

        def launcher(*args, **kwargs):  # pragma: no cover
            raise AssertionError("must not resume")

        result = drive.run_no_checks_repair(
            rows_by_key={(REPO, 7): row},
            projects_for={(REPO, 7): "blue"},
            live_units={(REPO, 7)},
            forge=ExplodingForge(),
            launcher=launcher,
            now=NOW,
            grace_s=0,
            worker_resumes={},
        )
        self.assertEqual(
            result,
            {
                "resumed": [],
                "refused": [],
                "forge_calls": 0,
                "forge_limited": False,
                "worker_resumes": {},
                "refused_resumes": {},
            },
        )

    def make_pr(self, merge_state="dirty"):
        return forgeiface.PullRequest(
            repo=REPO,
            number=11,
            state="open",
            base_ref="master",
            base_sha=BASE_SHA,
            head_ref="feat/7-x",
            head_sha=HEAD_SHA,
            author="a",
            from_fork=False,
            labels=(),
            checks_state="failing",
            merge_sha=None,
            merge_state=merge_state,
        )

    def make_forge(self, merge_state="dirty", check_count=0):
        pr = self.make_pr(merge_state=merge_state)

        class FakeForge:
            def pull_request(self, repo, number):
                return pr

            def total_checks(self, repo, sha):
                return check_count

        return FakeForge()

    def base_kwargs(self, **overrides):
        kwargs = {
            "rows_by_key": {(REPO, 7): self.make_row(NOW - GRACE - 10)},
            "projects_for": {(REPO, 7): "blue"},
            "live_units": {(REPO, 7)},
            "forge": self.make_forge(),
            "launcher": lambda *args, **kwargs: ("unit-1", ""),
            "now": NOW,
            "grace_s": GRACE,
            "worker_resumes": {},
        }
        kwargs.update(overrides)
        return kwargs

    def test_backoff_window_refuses_without_launch(self):
        launched = []

        def launcher(*args, **kwargs):  # pragma: no cover
            launched.append(args)
            raise AssertionError("must not launch inside the backoff window")

        saved = {(REPO, 7): {"agent": "drive-abc-7", "count": 1, "at": float(NOW - 10)}}
        result = drive.run_no_checks_repair(
            **self.base_kwargs(launcher=launcher, worker_resumes=saved)
        )
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("backoff", result["refused"][0][2])
        self.assertEqual(launched, [])
        self.assertEqual(result["worker_resumes"], saved)

    def test_exhausted_budget_refuses_without_launch(self):
        def launcher(*args, **kwargs):  # pragma: no cover
            raise AssertionError("must not launch past the budget")

        saved = {(REPO, 7): {"agent": "drive-abc-7", "count": 3, "at": float(NOW - 10)}}
        result = drive.run_no_checks_repair(
            **self.base_kwargs(launcher=launcher, worker_resumes=saved)
        )
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertIn("exhausted", result["refused"][0][2])
        self.assertEqual(result["worker_resumes"], saved)

    def test_elapsed_backoff_resumes_and_counts_again(self):
        saved = {(REPO, 7): {"agent": "drive-abc-7", "count": 1, "at": float(NOW - 10**6)}}
        result = drive.run_no_checks_repair(**self.base_kwargs(worker_resumes=saved))
        self.assertEqual(result["resumed"], [(REPO, 7)])
        self.assertEqual(result["worker_resumes"][(REPO, 7)]["count"], 2)

    def test_refused_launch_is_never_recorded(self):
        def launcher(*args, **kwargs):
            raise launch.CapFull(f"{REPO}#7: no free slot")

        events = []
        result = drive.run_no_checks_repair(**self.base_kwargs(launcher=launcher, events=events))
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(result["worker_resumes"], {})
        self.assertEqual(events, [])

    def test_skipped_keys_spend_no_forge_call(self):
        class ExplodingForge:
            def pull_request(self, repo, number):  # pragma: no cover
                raise AssertionError("must not read the forge for a skipped ticket")

            def total_checks(self, repo, sha):  # pragma: no cover
                raise AssertionError("must not read the forge for a skipped ticket")

        def launcher(*args, **kwargs):  # pragma: no cover
            raise AssertionError("must not resume a ticket this pass already launched")

        result = drive.run_no_checks_repair(
            **self.base_kwargs(forge=ExplodingForge(), launcher=launcher, skip_keys={(REPO, 7)})
        )
        self.assertEqual(result["resumed"], [])
        self.assertEqual(result["refused"], [])
        self.assertEqual(result["forge_calls"], 0)

    def test_idle_set_reaches_the_launcher(self):
        seen = []

        def launcher(project, repo, number, kind, holder, title, *, now, message, idle=()):
            seen.append(idle)
            return ("unit-1", "")

        drive.run_no_checks_repair(**self.base_kwargs(launcher=launcher, idle={"blue"}))
        self.assertEqual(seen, [{"blue"}])

    def test_clean_merge_state_reads_checks_but_never_resumes(self):
        result = drive.run_no_checks_repair(
            **self.base_kwargs(forge=self.make_forge(merge_state="clean"))
        )
        self.assertEqual(result["resumed"], [])
        self.assertEqual(result["refused"], [])
        self.assertEqual(result["forge_calls"], 2)


class NoChecksRepairCapTest(unittest.TestCase):
    def make_keyed_row(self, number, pr_number):
        pulls = (LinkedPull(number=pr_number, state="open", updated_at=NOW - GRACE - 10),)
        return TicketRow(
            repo=REPO, number=number, state="open", agent="drive-abc-7", pulls=pulls, title="t"
        )

    def make_forge(self):
        pr = forgeiface.PullRequest(
            repo=REPO,
            number=11,
            state="open",
            base_ref="master",
            base_sha=BASE_SHA,
            head_ref="feat/7-x",
            head_sha=HEAD_SHA,
            author="a",
            from_fork=False,
            labels=(),
            checks_state="failing",
            merge_sha=None,
            merge_state="dirty",
        )

        class FakeForge:
            def __init__(self):
                self.reads = 0

            def pull_request(self, repo, number):
                self.reads += 1
                return pr

            def total_checks(self, repo, sha):
                self.reads += 1
                return 0

        return FakeForge()

    def base_kwargs(self, rows, forge):
        return {
            "rows_by_key": rows,
            "projects_for": dict.fromkeys(rows, "blue"),
            "live_units": set(rows),
            "forge": forge,
            "launcher": lambda *args, **kwargs: ("unit-1", ""),
            "now": NOW,
            "grace_s": GRACE,
            "worker_resumes": {},
        }

    def test_forge_cap_stops_after_first_ticket_and_marks_limited(self):
        rows = {
            (REPO, 7): self.make_keyed_row(7, 11),
            (REPO, 8): self.make_keyed_row(8, 12),
            (REPO, 9): self.make_keyed_row(9, 13),
        }
        forge = self.make_forge()
        result = drive.run_no_checks_repair(**self.base_kwargs(rows, forge), forge_max_calls=2)
        self.assertEqual(result["forge_calls"], 2)
        self.assertEqual(forge.reads, 2)
        self.assertTrue(result["forge_limited"])
        self.assertEqual(result["resumed"], [(REPO, 7)])

    def test_zero_forge_cap_spends_nothing_and_marks_limited(self):
        rows = {(REPO, 7): self.make_keyed_row(7, 11)}
        forge = self.make_forge()
        result = drive.run_no_checks_repair(**self.base_kwargs(rows, forge), forge_max_calls=0)
        self.assertEqual(result["forge_calls"], 0)
        self.assertEqual(forge.reads, 0)
        self.assertTrue(result["forge_limited"])
        self.assertEqual(result["resumed"], [])
        self.assertEqual(result["refused"], [])

    def test_uncapped_repair_reports_not_limited(self):
        rows = {(REPO, 7): self.make_keyed_row(7, 11)}
        result = drive.run_no_checks_repair(**self.base_kwargs(rows, self.make_forge()))
        self.assertEqual(result["forge_calls"], 2)
        self.assertFalse(result["forge_limited"])
        self.assertEqual(result["resumed"], [(REPO, 7)])

    def test_non_int_forge_cap_fails_closed(self):
        for bad in (False, True, 2.5, "2"):
            with self.subTest(forge_max_calls=bad):
                rows = {(REPO, 7): self.make_keyed_row(7, 11)}
                forge = self.make_forge()
                result = drive.run_no_checks_repair(
                    **self.base_kwargs(rows, forge), forge_max_calls=bad
                )
                self.assertEqual(result["forge_calls"], 0)
                self.assertEqual(forge.reads, 0)
                self.assertTrue(result["forge_limited"])
                self.assertEqual(result["resumed"], [])
                self.assertEqual(result["refused"], [])


class NoChecksRepairPassAccountingTest(unittest.TestCase):
    """The launching pass folds repair reads into the rendered accounting.

    The repair outcome is stubbed: the pass must add its `forge_calls`
    to the `pulls calls` summary total and propagate `forge_limited`
    to the limited flag plus the stderr note. Without the fold, reads
    spent outside the rendered accounting stay invisible.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-no-checks-pass-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_pass(self, repair_outcome, **fields):
        store = stored(self.db, [(REPO, 7, "closed")])
        self.addCleanup(store.close)
        fake = FakeTracker()
        out, err = io.StringIO(), io.StringIO()

        def launcher(*args, **kwargs):  # pragma: no cover
            raise AssertionError("a closed ticket must not launch")

        values = {
            "plan": False,
            "found": [("blue", [(REPO, 7, "start")])],
            "policy_dir": self.policies,
            "fake_tracker": fake,
            "index_for": drive.pulls_index_for(lambda repo: fake),
            "launcher": launcher,
            "forge": object(),
            "no_checks_grace_s": GRACE,
        }
        values.update(fields)
        with mock.patch.object(
            drive, "run_no_checks_repair", return_value=repair_outcome
        ) as repair:
            code = drive_pass(store, self.lock, out, err, **values)
        return code, out.getvalue(), err.getvalue(), repair

    def test_limited_repair_folds_calls_and_flags_into_the_summary(self):
        outcome = {
            "resumed": [],
            "refused": [],
            "forge_calls": 3,
            "forge_limited": True,
            "worker_resumes": {},
        }
        code, out, err, repair = self.run_pass(outcome)
        self.assertEqual(code, 0)
        self.assertEqual(repair.call_count, 1)
        self.assertEqual(repair.call_args.kwargs["forge_max_calls"], drive.DEFAULT_PULLS_MAX_CALLS)
        self.assertIn("pulls calls 3", out)
        self.assertIn("pulls lookup limited", out)
        self.assertIn("no-checks repair limited", err)

    def test_unlimited_repair_folds_calls_without_the_limited_flag(self):
        outcome = {
            "resumed": [],
            "refused": [],
            "forge_calls": 2,
            "forge_limited": False,
            "worker_resumes": {},
        }
        code, out, err, repair = self.run_pass(outcome)
        self.assertEqual(code, 0)
        self.assertEqual(repair.call_count, 1)
        self.assertIn("pulls calls 2", out)
        self.assertNotIn("pulls lookup limited", out)
        self.assertNotIn("no-checks repair limited", err)


class NoChecksResumeTest(unittest.TestCase):
    def test_success_resumes_through_seam_and_journals(self):
        seen = []

        def resume_one(repo, number, message):
            seen.append((repo, number, message))
            return "unit-1"

        events = []
        result = drive.apply_no_checks_resumes(
            [(REPO, 7, "drive-abc-7", 11)],
            resume_one=resume_one,
            events=events,
            now=NOW,
        )
        self.assertEqual(result["resumed"], [(REPO, 7)])
        self.assertEqual(result["refused"], [])
        self.assertTrue(any("merge the base branch" in m for _, _, m in seen))
        self.assertEqual(len(events), 1)

    def test_refused_resume_journals_nothing(self):
        def resume_one(repo, number, message):
            raise launch.CapFull(f"{repo}#{number}: no free slot")

        events = []
        result = drive.apply_no_checks_resumes(
            [(REPO, 7, "drive-abc-7", 11)],
            resume_one=resume_one,
            events=events,
            now=NOW,
        )
        self.assertEqual(result["resumed"], [])
        self.assertEqual(len(result["refused"]), 1)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
