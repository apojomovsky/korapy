"""The drive pass: lock, read-only gating, the candidate table. Fakes only.

The lock is a real `flock`, but only over files inside temporary
directories; the store is a temporary board store; policies are stub
modules written to a temporary directory; every host read (projects,
live state, limits, quotas, ledger, labels) is injected plain data.
No tracker, no network, no subprocess, no real state dir.
"""

import argparse
import errno
import fcntl
import inspect
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from korapy import (
    admission,
    board,
    cli,
    dashboardapi,
    drive,
    drivehub,
    drivestate,
    hygiene,
    launch,
    quota_ledger,
    settings,
)
from korapy import syncli
from korapy import tracker
from korapy import projects as projects_mod
from korapy.github import tracker as ghtracker
from tests import support
from tests.test_board_adopt import AdoptingBoardTracker
from tests.test_sync import UnreadableListingStore
from tests.test_tracker import FakeRun, FakeTracker, reading


def stored(path, items):
    """A board store holding the given `(repo, number, state)` rows."""
    store = board.open_store(path)
    for repo, number, state in items:
        store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                kind="issue",
                title=f"Title {number}",
                body="Body",
                state=state,
                author="operator",
                labels=[],
                priority="",
                assignees=[],
                url=f"https://example.com/{repo}/{number}",
                tracker_updated_at=1000.0,
                extra={},
            ),
            operators=["operator"],
            now=1000.0,
        )
    return store


def policy_source(wants):
    """A stub policy module naming the given `(repo, number, kind)` wants."""
    lines = [
        "def eligible(rows, *, now):",
        "    from korapy.eligibility import StartRequest",
        "    return [",
    ]
    for repo, number, kind in wants:
        lines.append(f"        StartRequest({repo!r}, {number!r}, {kind!r}),")
    lines.append("    ]")
    return "\n".join(lines) + "\n"


def project_named(name, entry=None, root=None):
    """A registered project, optionally naming a policy entry."""
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root or os.path.join(tempfile.gettempdir(), "korapy-drive-ops", name),
        eligibility=entry,
    )


def driven_for(found, store):
    """`{project name: fixture repos}` so an older test drives its rows.

    `found` is `[(name, wants)]` or `[Project]` (`Project` is a
    named tuple, so a plain-tuple check alone cannot tell them
    apart); the repos are the policy wants plus the store rows, so
    every fixture row and every request stays driven exactly as
    before scoping existed. Tests that pin scoping pass `driven`
    explicitly instead.
    """
    names = [entry[0] if type(entry) is tuple else entry.name for entry in found]
    repos = set()
    for entry in found:
        if type(entry) is tuple:
            repos.update(repo for repo, _number, _kind in entry[1])
    try:
        repos.update(item.repo for item in store.items())
    except (board.StoreError, sqlite3.Error):
        pass
    return {name: frozenset(repos) for name in names}


def assert_quiet_except_bucket(testcase, err_text):
    """stderr holds only the pass-summary bucket lines (start and end)."""
    lines = err_text.splitlines()
    testcase.assertTrue(
        all(line.startswith("korapy drive: bucket ") for line in lines),
        err_text,
    )


def hermetic_pass(store, lock_path, out, err, plan=True, found=(), policy_dir=None, **fields):
    """`run_pass` with every host read injected: no outside world."""
    fallback_driven = driven_for(found, store)
    if policy_dir is not None and found:
        entries = []
        for name, wants in found:
            path = os.path.join(policy_dir, name + ".py")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(policy_source(wants))
            entries.append(project_named(name, path + ":eligible"))
        found = entries
    values = {
        "plan": plan,
        "store": store,
        "lock_path": lock_path,
        "out": out,
        "err": err,
        "now": 2000.0,
        "projects_fn": lambda: list(found),
        "live": frozenset(),
        "limits": admission.Limits(total=4),
        "quotas": {},
        "ledger": {},
        "read_labels": lambda kind, repo, number: [],
        "hold_label": "hold",
        "present_agents": frozenset(),
        "live_units": frozenset(),
        "gone_s": 3600.0,
    }
    values.update(fields)
    values.setdefault("driven", fallback_driven)
    return drive.run_pass(**values)


class RenderTest(unittest.TestCase):
    def test_rows_print_with_verdict_and_reason_plus_summary(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="start",
                    reason="fresh",
                ),
                drive.Candidate(
                    project="red",
                    repo="app",
                    number=9,
                    kind="start",
                    verdict="skip",
                    reason="held",
                ),
            ],
            label="plan",
        )
        self.assertIn("blue app#7: start (fresh)", text)
        self.assertIn("red app#9: skip (held)", text)
        self.assertTrue(text.splitlines()[-1].startswith("plan:"))
        self.assertIn("2 candidate(s)", text)
        self.assertIn("would start 1", text)

    def test_rows_without_a_project_print_bare(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="skip",
                    reason="withdrawn by this pass",
                ),
            ],
            label="plan",
        )
        self.assertIn("app#7: skip (withdrawn by this pass)", text)

    def test_summary_counts_each_proceeding_kind_separately(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=1,
                    kind="start",
                    verdict="start",
                    reason="fresh",
                ),
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=2,
                    kind="resume",
                    verdict="resume",
                    reason="back",
                ),
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=3,
                    kind="review",
                    verdict="review",
                    reason="slot",
                ),
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=4,
                    kind="fix",
                    verdict="fix",
                    reason="round",
                ),
                drive.Candidate(
                    project="red",
                    repo="app",
                    number=5,
                    kind="resume",
                    verdict="skip",
                    reason="held",
                ),
            ],
            label="plan",
        )
        self.assertIn("5 candidate(s)", text)
        self.assertIn("would start 1", text)
        self.assertIn("would resume 1", text)
        self.assertIn("would review 1", text)
        self.assertIn("would fix 1", text)

    def test_summary_names_the_pulls_call_count(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="start",
                    reason="fresh",
                ),
            ],
            label="pass",
            plan=False,
            pulls_calls=3,
        )
        self.assertIn("pass: 1 candidate(s)", text)
        self.assertIn("started 1", text)
        self.assertIn("pulls calls 3", text)

    def test_summary_counts_zero_pulls_calls_by_default(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="start",
                    reason="fresh",
                ),
            ],
            label="plan",
        )
        self.assertIn("pulls calls 0", text)

    def test_summary_flags_a_limited_pulls_lookup(self):
        text = drive.render(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="skip",
                    reason="app#7: linked pulls unreadable, start refused (pulls lookup limited)",
                ),
            ],
            label="pass",
            plan=False,
            pulls_calls=1,
            pulls_limited=True,
        )
        self.assertIn("pulls calls 1", text)
        self.assertIn("pulls lookup limited", text)


class RenderJsonTest(unittest.TestCase):
    """`render_json` locks the `--plan --json` document `docs/commands.md` names."""

    def test_document_locks_the_documented_keys(self):
        text = drive.render_json(
            [
                drive.Candidate(
                    project="blue",
                    repo="app",
                    number=7,
                    kind="start",
                    verdict="start",
                    reason="fresh",
                ),
            ],
            label="plan",
            pulls_calls=2,
            pulls_limited=True,
            branch_calls=1,
        )
        document = json.loads(text)
        self.assertEqual(
            set(document),
            {"label", "candidates", "pulls_calls", "pulls_limited", "branch_calls"},
        )
        self.assertEqual(document["label"], "plan")
        self.assertEqual(document["pulls_calls"], 2)
        self.assertTrue(document["pulls_limited"])
        self.assertEqual(document["branch_calls"], 1)
        (row,) = document["candidates"]
        self.assertEqual(
            row,
            {
                "project": "blue",
                "repo": "app",
                "number": 7,
                "kind": "start",
                "verdict": "start",
                "reason": "fresh",
            },
        )

    def test_document_lists_every_row_in_table_order(self):
        rows = [
            drive.Candidate(
                project="blue",
                repo="app",
                number=7,
                kind="start",
                verdict="start",
                reason="fresh",
            ),
            drive.Candidate(
                project="red",
                repo="app",
                number=9,
                kind="start",
                verdict="skip",
                reason="held",
            ),
        ]
        document = json.loads(drive.render_json(rows, label="plan"))
        self.assertEqual(
            document["candidates"],
            [
                {
                    "project": "blue",
                    "repo": "app",
                    "number": 7,
                    "kind": "start",
                    "verdict": "start",
                    "reason": "fresh",
                },
                {
                    "project": "red",
                    "repo": "app",
                    "number": 9,
                    "kind": "start",
                    "verdict": "skip",
                    "reason": "held",
                },
            ],
        )

    def test_backfill_key_is_absent_unless_the_preview_ran(self):
        plain = json.loads(drive.render_json([], label="plan"))
        self.assertNotIn("backfill", plain)
        preview = {"would_release": [], "summary": {"released": 0}}
        document = json.loads(drive.render_json([], label="plan", backfill=preview))
        self.assertEqual(document["backfill"], preview)


class PullsLookupPassTest(unittest.TestCase):
    """The batched pulls lookup over a full pass. Fakes only."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-pulls-pass-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_pass(self, store, plan=False, found=(), **fields):
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store, self.lock, out, err, plan=plan, found=found, policy_dir=self.policies, **fields
        )
        return code, out.getvalue(), err.getvalue()

    def test_a_store_with_hundreds_of_rows_costs_one_pulls_listing(self):
        numbers = list(range(1, 301))
        store = stored(self.db, [("app", number, "open") for number in numbers])
        self.addCleanup(store.close)
        gh = FakeRun()
        gh.add(
            "repos/app/issues?state=all&sort=updated&direction=asc&per_page=100",
            [],
        )
        gh.add(
            "repos/app/pulls?state=open&sort=updated&direction=asc&per_page=100",
            [],
        )
        gh.add(
            "repos/app/pulls?state=closed&sort=updated&direction=desc&per_page=100",
            [],
        )
        adapter = ghtracker.GithubTracker(gh)
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", number, "start") for number in numbers])],
            tracker_factory=lambda repo: adapter,
            index_for=drive.pulls_index_for(lambda repo: adapter),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        pulls_calls = [call for call in gh.calls if call[1].startswith("repos/app/pulls?")]
        self.assertEqual(len(pulls_calls), 2)
        self.assertIn("pulls calls 2", out)

    def test_a_pass_with_no_fetchable_candidate_lists_nothing(self):
        store = stored(self.db, [("app", 7, "closed")])
        self.addCleanup(store.close)
        fake = FakeTracker()
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertEqual([call for call in fake.calls if call[0] == "pulls_index"], [])
        self.assertIn("pulls calls 0", out)

    def test_a_capped_pass_reports_limited_and_refuses_starts(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker()
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            pulls_max_calls=0,
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("pulls lookup limited", out)
        self.assertIn("linked pulls unreadable, start refused (pulls lookup limited", out)
        self.assertIn("pulls lookup limited", out.splitlines()[-1])

    def test_fix_on_a_live_claimed_row_with_unreadable_pulls_is_refused(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index_errors["app"] = "tracker down"
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "fix")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("linked pulls unreadable, fix refused", out)
        self.assertIn("tracker down", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_resume_on_a_live_claimed_row_with_unreadable_pulls_is_refused(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index_errors["app"] = "tracker down"
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "resume")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("linked pulls unreadable, resume refused", out)
        self.assertIn("tracker down", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_fix_on_a_live_claimed_row_with_a_held_pull_is_hold_skipped(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 12, kind="pr", state="open")]}
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "fix")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            read_labels=lambda kind, repo, number: ["hold"] if kind == "pr" else [],
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("app#12", out)
        self.assertIn("pulls calls 1", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_takeover_start_on_a_live_claimed_row_with_unreadable_pulls_is_refused(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index_errors["app"] = "tracker down"
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            finished_for={("app", 7): ("drive-host-1-x", "worker")},
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("linked pulls unreadable, review refused", out)
        self.assertIn("tracker down", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_takeover_start_on_a_live_claimed_row_with_a_held_pull_is_hold_skipped(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index["app"] = {7: [reading("app", 12, kind="pr", state="open")]}
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            finished_for={("app", 7): ("drive-host-1-x", "worker")},
            read_labels=lambda kind, repo, number: ["hold"] if kind == "pr" else [],
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("app#12", out)
        self.assertIn("pulls calls 1", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_takeover_starts_in_one_repo_share_a_single_listing(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        store.claim("app", 8, "drive-host-1-y", "host-1", now=1000.0)
        fake = FakeTracker()
        fake.index_errors["app"] = "tracker down"
        code, out, _ = self.run_pass(
            store,
            plan=False,
            found=[("blue", [("app", 7, "start"), ("app", 8, "start")])],
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7), ("blue", "app", 8)}),
            finished_for={
                ("app", 7): ("drive-host-1-x", "worker"),
                ("app", 8): ("drive-host-1-y", "worker"),
            },
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("app#7: linked pulls unreadable, review refused", out)
        self.assertIn("app#8: linked pulls unreadable, review refused", out)
        self.assertEqual(len([call for call in fake.calls if call[0] == "pulls_index"]), 1)

    def test_a_bad_pulls_setting_is_recorded_and_the_pass_caps_at_the_default(self):
        from korapy import eligibility

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        items = store.items()
        project = project_named("blue", entry="dummy:eligible")
        policy = eligibility.LoadedPolicy(
            project="blue",
            entry="dummy:eligible",
            func=lambda rows, *, now: [eligibility.StartRequest("app", 7, "start")],
        )
        fake = FakeTracker()
        out = io.StringIO()
        real_load = drive.settings.load

        def bad_host_budget(*args, **kwargs):
            # Only the host load fails: the project loads succeed, so
            # the pre-pass selects (no broken-settings skip) and the
            # pass records the bad pulls budget and caps at the
            # default. A global failure would skip the pre-pass first
            # and leave nothing to cap.
            root = kwargs.get("root", args[0] if args else None)
            if root is None:
                raise settings.SettingsError("bad pulls budget")
            return real_load(*args, **kwargs)

        with (
            mock.patch.object(eligibility, "load_policy", return_value=policy),
            mock.patch.object(drive.settings, "load", side_effect=bad_host_budget),
        ):
            gated, problems, _, pulls_calls, pulls_limited, _, _ = drive._gate_all(
                items,
                [project],
                out,
                now=2000.0,
                live_set=frozenset(),
                limits=admission.Limits(total=4),
                quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
                pool=None,
                ledger_data={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                fix_threshold="high",
                index_for=drive.pulls_index_for(lambda repo: fake),
                pulls_max_calls=None,
                driven={"blue": frozenset({"app"})},
            )
        self.assertEqual(len(problems), 1)
        self.assertIn("bad pulls budget", problems[0])
        self.assertEqual(
            [call for call in fake.calls if call[0] == "pulls_index"],
            [("pulls_index", "app", drive.DEFAULT_PULLS_MAX_CALLS)],
        )
        self.assertEqual(pulls_calls, 1)
        self.assertFalse(pulls_limited)
        self.assertEqual(len(gated), 1)


class PullsBudgetValidationTest(unittest.TestCase):
    """`drive.pulls_max_calls` takes only a positive integer."""

    def test_the_validator_refuses_anything_but_a_positive_integer(self):
        for value in (0, -3, True, "x"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    drive._positive_calls(value)

    def test_the_validator_passes_a_positive_integer_through(self):
        self.assertEqual(drive._positive_calls(1), 1)
        self.assertEqual(drive._positive_calls(20), 20)

    def test_the_resolver_names_the_key(self):
        for value in (0, -3, True, "x"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(settings.SettingsError, "drive.pulls_max_calls"):
                    settings.resolve(project={"drive": {"pulls_max_calls": value}})

    def test_a_bad_file_value_names_the_file_and_key(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-pulls-budget-"))
        config = os.path.join(tmp, "config")
        os.makedirs(config)
        root = os.path.join(tmp, "ops")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("[drive]\npulls_max_calls = 0\n")
        with self.assertRaisesRegex(
            settings.SettingsError, r"korapy\.toml.*drive\.pulls_max_calls"
        ):
            settings.load(root=root, env={"KORAPY_CONFIG": config})


class RestBudgetSettingTest(unittest.TestCase):
    """`drive.rest_max_calls` is registered, defaulted and validated."""

    def test_default_caps_a_pass_at_the_refill_rate(self):
        self.assertEqual(drive.DEFAULT_REST_MAX_CALLS, 300)
        self.assertEqual(settings.REGISTRY["drive.rest_max_calls"].default, 300)

    def test_the_resolver_names_the_key(self):
        for value in (0, -3, True, "x"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(settings.SettingsError, "drive.rest_max_calls"):
                    settings.resolve(project={"drive": {"rest_max_calls": value}})

    def test_a_bad_file_value_names_the_file_and_key(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-rest-budget-"))
        config = os.path.join(tmp, "config")
        os.makedirs(config)
        root = os.path.join(tmp, "ops")
        os.makedirs(root)
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("[drive]\nrest_max_calls = 0\n")
        with self.assertRaisesRegex(settings.SettingsError, r"korapy\.toml.*drive\.rest_max_calls"):
            settings.load(root=root, env={"KORAPY_CONFIG": config})


class BrokenAuditSettingPassTest(unittest.TestCase):
    """A broken `sync.audit_per_pass` fails the pass naming the setting."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-audit-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_pass(self, store, plan=False, found=(), **fields):
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store, self.lock, out, err, plan=plan, found=found, policy_dir=self.policies, **fields
        )
        return code, out.getvalue(), err.getvalue()

    def test_a_broken_audit_setting_names_the_setting_and_exits_4(self):
        # The ticket's scenario: KORAPY_SYNC_AUDIT_PER_PASS=many. The
        # pass reports the setting and exits 4 with nothing synced and
        # nothing launched, instead of aborting with a generic
        # "pass failed" line.
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        fake = FakeTracker([reading("app", 7, updated_at=2000.0)])
        with mock.patch.dict(os.environ, {"KORAPY_SYNC_AUDIT_PER_PASS": "many"}):
            code, _out, err = self.run_pass(
                store,
                plan=False,
                found=[("blue", [("app", 7, "start")])],
                tracker_factory=lambda repo: fake,
                stale_after=10**12,
                launcher=None,
            )
        self.assertEqual(code, 4)
        self.assertIn("KORAPY_SYNC_AUDIT_PER_PASS", err)
        self.assertNotIn("pass failed", err)
        self.assertEqual(fake.calls, [])


class BrokenPolicyIsolationTest(unittest.TestCase):
    """One broken policy skips only its project; the pass still runs others."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-broken-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_broken_policy_skips_only_that_project(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        good_path = os.path.join(self.policies, "good.py")
        with open(good_path, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("app", 7, "start")]))
        good = project_named("good", good_path + ":eligible")
        bad = project_named("bad", "missing_policy_xyz:eligible")
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=True,
            found=[good, bad],
            driven={"good": frozenset({"app"}), "bad": frozenset({"app"})},
        )
        self.assertEqual(code, 4)
        named = [line for line in err.getvalue().splitlines() if "project bad" in line]
        self.assertEqual(len(named), 1)
        self.assertIn("missing_policy_xyz:eligible", named[0])
        self.assertIn("good app#7: start", out.getvalue())

    def test_a_pulls_seam_loads_the_good_policy_once_and_reports_the_rest(self):
        from korapy import eligibility

        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        counter = os.path.join(self.tmp.name, "imports.log")
        good_path = os.path.join(self.policies, "good.py")
        with open(good_path, "w", encoding="utf-8") as handle:
            handle.write(
                "\n".join(
                    [
                        f"with open({counter!r}, 'a', encoding='utf-8') as _h:",
                        "    _h.write('imported\\n')",
                        "def eligible(rows, *, now):",
                        "    from korapy.eligibility import StartRequest",
                        "    return [StartRequest('app', 7, 'start')]",
                        "",
                    ]
                )
            )
        good = project_named("good", good_path + ":eligible")
        bad = project_named("bad", "missing_policy_xyz:eligible")
        none = project_named("none")
        fake = FakeTracker()
        out = io.StringIO()
        gated, problems, _requested, pulls_calls, pulls_limited, _, _ = drive._gate_all(
            store.items(),
            [good, bad, none],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={
                name: drive.QuotaSource(chains={}, stale_after=10**12)
                for name in ("good", "bad", "none")
            },
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            fix_threshold="high",
            index_for=drive.pulls_index_for(lambda repo: fake),
            pulls_max_calls=5,
            driven={
                "good": frozenset({"app"}),
                "bad": frozenset({"app"}),
                "none": frozenset(),
            },
        )
        with open(counter, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "imported\n")
        self.assertEqual(len(problems), 1)
        self.assertIn("bad", problems[0])
        self.assertIn("missing_policy_xyz:eligible", problems[0])
        self.assertEqual(
            out.getvalue().splitlines(),
            [f"project none: {eligibility.no_entry_line('none')}"],
        )
        self.assertEqual([row.project for row in gated], ["good"])
        self.assertIn(("pulls_index", "app", 5), fake.calls)
        self.assertEqual(pulls_calls, 1)
        self.assertFalse(pulls_limited)


class PolicyLoadOnceTest(unittest.TestCase):
    """Each resolving policy imports once per pass, not once per loop."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-policy-once-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_pass_with_a_pulls_lookup_imports_each_policy_once(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        counter = os.path.join(self.tmp.name, "imports.log")
        policy_path = os.path.join(self.policies, "blue.py")
        with open(policy_path, "w", encoding="utf-8") as handle:
            handle.write(
                "\n".join(
                    [
                        f"with open({counter!r}, 'a', encoding='utf-8') as _h:",
                        "    _h.write('imported\\n')",
                        "def eligible(rows, *, now):",
                        "    from korapy.eligibility import StartRequest",
                        "    return [StartRequest('app', 7, 'start')]",
                        "",
                    ]
                )
            )
        project = project_named("blue", policy_path + ":eligible")
        fake = FakeTracker()
        out = io.StringIO()
        gated, problems, _requested, _calls, _limited, _, _ = drive._gate_all(
            store.items(),
            [project],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            fix_threshold="high",
            index_for=drive.pulls_index_for(lambda repo: fake),
            pulls_max_calls=5,
            driven={"blue": frozenset({"app"})},
        )
        self.assertEqual(problems, [])
        self.assertEqual(len(gated), 1)
        with open(counter, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "imported\n")


class NoEntrySkipLineTest(unittest.TestCase):
    """A project without an entry prints the shared eligibility skip line."""

    def test_the_gate_prints_the_eligibility_no_entry_line(self):
        from korapy import eligibility

        project = project_named("blue")
        out = io.StringIO()
        gated, problems, _requested, _calls, _limited, _, _ = drive._gate_all(
            [],
            [project],
            out,
            now=2000.0,
            live_set=frozenset(),
            limits=admission.Limits(total=4),
            quota_for={"blue": drive.QuotaSource(chains={}, stale_after=10**12)},
            pool=None,
            ledger_data={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            fix_threshold="high",
            index_for=None,
            pulls_max_calls=5,
            driven={"blue": frozenset()},
        )
        self.assertEqual(gated, [])
        self.assertEqual(problems, [])
        self.assertEqual(
            out.getvalue().splitlines(),
            [f"project blue: {eligibility.no_entry_line('blue')}"],
        )


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def run_pass(self, store, plan=True, found=(), **fields):
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store, self.lock, out, err, plan=plan, found=found, policy_dir=self.policies, **fields
        )
        return code, out.getvalue(), err.getvalue()

    def test_plan_prints_gated_verdict_rows_and_exits_zero(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 9, "closed"), ("api", 2, "open")])
        self.addCleanup(store.close)
        code, out, err = self.run_pass(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("app#7: start", out)
        self.assertNotIn("app#9", out)
        self.assertNotIn("api#2", out)
        self.assertIn("would start 1", out)

    def test_plan_with_no_projects_prints_an_empty_table(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, err = self.run_pass(store)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertNotIn("app#7", out)
        self.assertIn("0 candidate(s)", out)

    def test_plan_leaves_store_and_outbox_untouched(self):
        store = stored(self.db, [("app", 7, "open")])
        store.enqueue("app", 7, "status", "working", now=1500.0)
        store.close()
        with open(self.db, "rb") as handle:
            before_bytes = handle.read()
        store = board.open_store(self.db)
        self.addCleanup(store.close)
        code, _, _ = self.run_pass(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        store.close()
        with open(self.db, "rb") as handle:
            after_bytes = handle.read()
        self.assertEqual(before_bytes, after_bytes)
        store = board.open_store(self.db)
        self.addCleanup(store.close)
        self.assertEqual(len(store.outbox_rows()), 1)

    def test_plan_on_empty_store_exits_zero(self):
        store = board.open_store(self.db)
        self.addCleanup(store.close)
        code, out, _ = self.run_pass(store)
        self.assertEqual(code, 0)
        self.assertIn("0 candidate", out)

    def test_plan_never_takes_the_lock(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with open(self.lock, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            code, out, err = self.run_pass(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("app#7: start", out)

    def test_plan_with_a_persistent_holder_lock_skips_the_capture(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with mock.patch.object(
            drive,
            "finished_holders",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            code, out, err = self.run_pass(
                store,
                found=[("blue", [("app", 7, "start")])],
                agent_states={},
            )
        self.assertEqual(code, 0)
        self.assertIn("app#7: start", out)
        self.assertIn("finished holder capture skipped", err)

    def test_non_plan_pass_takes_and_releases_the_lock(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, err = self.run_pass(store, plan=False, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        # The only stderr is the bucket summary (start and end levels).
        lines = err.splitlines()
        self.assertTrue(lines)
        self.assertTrue(
            all(line.startswith("korapy drive: bucket ") for line in lines),
            err,
        )
        self.assertIn("app#7: start", out)
        with open(self.lock, "r") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_second_concurrent_non_plan_pass_exits_two(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with open(self.lock, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            code, _, err = self.run_pass(store, plan=False)
        self.assertEqual(code, 2)
        self.assertIn("already running", err)

    def test_lock_setup_failure_is_exit_four(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w") as handle:
            handle.write("not a directory")
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            os.path.join(blocker, "drive.lock"),
            out,
            err,
            plan=False,
        )
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err.getvalue())
        self.assertNotIn("already running", err.getvalue())

    def test_corrupt_row_is_exit_four(self):
        store = stored(self.db, [("app", 7, "open")])
        store.close()
        raw = sqlite3.connect(self.db)
        try:
            raw.execute("INSERT INTO items(repo, number, labels) VALUES('app', 1, 'bogus')")
            raw.commit()
        finally:
            raw.close()
        store = board.open_store(self.db)
        self.addCleanup(store.close)
        code, _, err = self.run_pass(store)
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err)

    def test_raw_sqlite_error_is_exit_four(self):
        class BrokenStore:
            def items(self, **kwargs):
                raise sqlite3.OperationalError("boom")

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(BrokenStore(), self.lock, out, err)
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err.getvalue())

    def test_plan_summary_says_plan(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, _ = self.run_pass(store, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[-1].startswith("plan:"), out)

    def test_locking_pass_summary_says_pass(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, _ = self.run_pass(store, plan=False, found=[("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        self.assertTrue(out.splitlines()[-1].startswith("pass:"), out)

    def test_plan_json_prints_the_documented_document(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        path = os.path.join(self.policies, "blue.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("app", 7, "start")]))
        out, err = io.StringIO(), io.StringIO()
        code = drive._pass(
            store,
            out,
            err,
            label="plan",
            now=2000.0,
            projects_fn=lambda: [project_named("blue", path + ":eligible")],
            live=frozenset(),
            limits=admission.Limits(total=4),
            quotas={},
            ledger={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            pool={},
            driven={"blue": frozenset({"app"})},
            as_json=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        document = json.loads(out.getvalue())
        self.assertEqual(
            set(document),
            {"label", "candidates", "pulls_calls", "pulls_limited", "branch_calls"},
        )
        self.assertEqual(document["label"], "plan")
        self.assertEqual(document["pulls_calls"], 0)
        self.assertFalse(document["pulls_limited"])
        self.assertEqual(document["branch_calls"], 0)
        (row,) = document["candidates"]
        self.assertEqual(
            set(row),
            {"project", "repo", "number", "kind", "verdict", "reason"},
        )
        self.assertEqual(
            (row["project"], row["repo"], row["number"], row["kind"], row["verdict"]),
            ("blue", "app", 7, "start", "start"),
        )
        self.assertTrue(row["reason"])

    def test_non_contention_flock_error_is_exit_four(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        real = drivestate._flock

        def broken(_fd: int, _op: int) -> None:
            raise OSError(errno.ENOLCK, "No locks available")

        drivestate._flock = broken
        try:
            code, _, err = self.run_pass(store, plan=False)
        finally:
            drivestate._flock = real
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err)
        self.assertNotIn("already running", err)

    def test_unreadable_live_state_is_exit_three(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        env = dict(
            kept,
            KORAPY_CONFIG=os.path.join(self.tmp.name, "config"),
            KORAPY_STATE=os.path.join(self.tmp.name, "state"),
        )

        def broken(*args, **kwargs):
            raise RuntimeError("unit listing unreachable")

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(launch, "admission_state", broken),
        ):
            out, err = io.StringIO(), io.StringIO()
            code = hermetic_pass(store, self.lock, out, err, projects_fn=lambda: [], live=None)
        self.assertEqual(code, 3)
        self.assertIn("cannot read live state", err.getvalue())

    def test_corrupt_ledger_is_exit_four(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        with mock.patch.object(
            quota_ledger,
            "load",
            side_effect=quota_ledger.LedgerError("quota ledger is corrupt"),
        ):
            out, err = io.StringIO(), io.StringIO()
            code = hermetic_pass(store, self.lock, out, err, projects_fn=lambda: [], ledger=None)
        self.assertEqual(code, 4)
        self.assertIn("korapy drive:", err.getvalue())

    def test_project_registry_load_failure_is_exit_four(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)

        def broken():
            raise projects_mod.ProjectsError("projects.d/blue.toml: boom")

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(store, self.lock, out, err, projects_fn=broken)
        self.assertEqual(code, 4)
        self.assertIn("blue.toml", err.getvalue())


class LockPathTest(unittest.TestCase):
    def test_lock_path_comes_from_the_state_dir(self):
        tmp = support.tmp_dir(self, "korapy-drive-state-")
        old = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = tmp.name
        try:
            from korapy import paths

            self.assertEqual(drive.lock_path(), os.path.join(paths.state_dir(), "drive.lock"))
            self.assertEqual(drive.lock_path(), os.path.join(tmp.name, "drive.lock"))
        finally:
            if old is None:
                del os.environ["KORAPY_STATE"]
            else:
                os.environ["KORAPY_STATE"] = old


class StatePathsTest(unittest.TestCase):
    def test_every_drive_state_path_comes_from_the_state_dir(self):
        tmp = support.tmp_dir(self, "korapy-drive-state-")
        old = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = tmp.name
        try:
            from korapy import paths

            state = paths.state_dir()
            self.assertEqual(drive.lock_path(), os.path.join(state, "drive.lock"))
            self.assertEqual(drive.drive_dir(), os.path.join(state, "drive"))
            self.assertEqual(drive.journal_path(), os.path.join(state, "drive", "journal.jsonl"))
            self.assertEqual(drive.pause_path(), os.path.join(state, "drive.pause"))
            self.assertEqual(drive.day_path(), os.path.join(state, "drive.starts.json"))
            self.assertEqual(drive.restarts_path(), os.path.join(state, "drive-restarts.json"))
        finally:
            if old is None:
                del os.environ["KORAPY_STATE"]
            else:
                os.environ["KORAPY_STATE"] = old


class HostFullExitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-full-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_full_host_with_no_starts_exits_zero_not_75(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        launcher = mock.MagicMock()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            live=frozenset({("blue", "app", 1)}),
            limits=admission.Limits(total=1, projects={"blue": {"floor": 0, "ceiling": None}}),
            launcher=launcher,
            host="host-1",
        )
        # A saturated host is not an error: the pass did its dispatch
        # work, so it exits 0, never cli.NO_SLOT (75, "no free slot").
        self.assertEqual(code, drive.OK)
        self.assertNotEqual(code, cli.NO_SLOT)
        self.assertIn("host full", out.getvalue())
        launcher.assert_not_called()


class WaiterTest(unittest.TestCase):
    """Fresh starts wait while a resume or review waits only on capacity.

    The pass orders resumes, fixes and reviews before fresh starts; a
    fresh start that would otherwise proceed is refused while a resume
    or review is skipped only on capacity, and the refusal names the
    waiting ticket, so the coordinator reads it as waiting, not failure.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-waiter-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_fresh_start_names_the_capacity_blocked_resume(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "resume"), ("app", 8, "start")])],
            policy_dir=self.policies,
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7)}),
            limits=admission.Limits(total=1),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, drive.OK)
        text = out.getvalue()
        self.assertIn("app#7: skip", text)
        self.assertIn("app#8: skip", text)
        skipped = [line for line in text.splitlines() if "app#8: skip" in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn("app#7", skipped[0])

    def test_a_floor_start_waits_while_a_resume_waits_on_capacity(self):
        store = stored(self.db, [("app", 7, "open"), ("app", 8, "open")])
        self.addCleanup(store.close)
        store.claim("app", 7, "drive-host-1-x", "host-1", now=1000.0)
        fake = FakeTracker()
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[
                ("blue", [("app", 7, "resume")]),
                ("green", [("app", 8, "start")]),
            ],
            policy_dir=self.policies,
            tracker_factory=lambda repo: fake,
            index_for=drive.pulls_index_for(lambda repo: fake),
            live=frozenset({("blue", "app", 7), ("blue", "app", 9)}),
            limits=admission.Limits(
                total=2,
                projects={"blue": {"floor": 0}, "green": {"floor": 1}},
            ),
            stale_after=10**12,
            launcher=None,
        )
        self.assertEqual(code, drive.OK)
        text = out.getvalue()
        skipped = [line for line in text.splitlines() if "app#8: skip" in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn("app#7", skipped[0])


class CmdDriveTest(unittest.TestCase):
    def test_json_without_plan_is_a_usage_error(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, json=True, drive_verb=None))
        self.assertEqual(code, 4)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("--plan", err.getvalue())

    def test_unreadable_store_is_exit_four(self):
        tmp = support.tmp_dir(self, "korapy-drive-cmd-")
        with open(os.path.join(tmp.name, "board.sqlite"), "w") as handle:
            handle.write("not a database")
        old = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = tmp.name
        try:
            code = drivehub.cmd_drive(argparse.Namespace(plan=True))
        finally:
            if old is None:
                del os.environ["KORAPY_STATE"]
            else:
                os.environ["KORAPY_STATE"] = old
        self.assertEqual(code, 4)


class CmdDriveMapFailureTest(unittest.TestCase):
    """A broken project config at map-build time refuses the pass.

    `production_repo_maps` raising `SettingsError` through `cmd_drive`
    exits 4 in both the plan and the claiming path, naming the
    problem, instead of joining the pass against a guessed map.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-map-")
        self.out, self.err = io.StringIO(), io.StringIO()

    def run_cmd(self, plan):
        host_settings = settings.resolve(
            env={}, flags={"drive.max_starts_per_day": 50, "board.hold_label": "paused"}
        )
        with (
            mock.patch.object(drive.board, "open_store", return_value=mock.MagicMock()),
            mock.patch.object(drive.settings, "load", return_value=host_settings),
            mock.patch.object(drive.projects, "load_all", return_value=[]),
            mock.patch.object(
                drive,
                "production_repo_maps",
                side_effect=settings.SettingsError("test config names no tracker repo"),
            ),
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            return drivehub.cmd_drive(argparse.Namespace(plan=plan, drive_verb=None))

    def test_plan_with_a_broken_repo_map_is_a_usage_error(self):
        self.assertEqual(self.run_cmd(plan=True), 4)
        self.assertIn("korapy drive: test config names no tracker repo", self.err.getvalue())

    def test_claiming_with_a_broken_repo_map_is_a_usage_error(self):
        self.assertEqual(self.run_cmd(plan=False), 4)
        self.assertIn("korapy drive: test config names no tracker repo", self.err.getvalue())


class BackfillWiringTest(unittest.TestCase):
    """Both drive branches resolve the backfill per driven project.

    The plan preview and the claiming pass share
    `drive.backfill_config_for_pass`: each branch calls it with its
    registered projects and driven map, threads its config into
    `run_pass`, and refuses with exit 4 on its problem.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-backfill-")
        self.out, self.err = io.StringIO(), io.StringIO()
        self.old_state = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = self.tmp.name

    def tearDown(self):
        if self.old_state is None:
            del os.environ["KORAPY_STATE"]
        else:
            os.environ["KORAPY_STATE"] = self.old_state

    def project(self, name="p"):
        root = os.path.join(self.tmp.name, name)
        os.makedirs(root, exist_ok=True)
        return projects_mod.Project(name=name, unit_prefix=f"{name}-agent-", root=root)

    def host_settings(self):
        return settings.resolve(
            env={},
            flags={"drive.max_starts_per_day": 50, "board.hold_label": "paused"},
        )

    def plan_inputs(self, registered, driven):
        return {
            "registered": registered,
            "resolved": {},
            "repo_map": {},
            "agent_states": {},
            "agent_tickets": {},
            "finished_for": {},
            "agent_roles": {},
            "review_reader": mock.MagicMock(),
            "live_units": frozenset(),
            "held_worktrees": {},
            "driven": driven,
            "operators": {"owner/app": ["alice"]},
        }

    def test_plan_threads_the_shared_backfill_config(self):
        from korapy import backfill

        registered = [self.project()]
        driven = {"p": ["owner/app"]}
        config = backfill.BackfillConfig(enabled=True)
        host = self.host_settings()
        with (
            mock.patch.object(drive.board, "open_store", return_value=mock.MagicMock()),
            mock.patch.object(drive.settings, "load", return_value=host),
            mock.patch.object(
                drive,
                "production_plan_inputs",
                return_value=(self.plan_inputs(registered, driven), None, None),
            ),
            mock.patch.object(drive, "production_load_inputs", return_value=(1.0, 1.2, 3)),
            mock.patch.object(drivehub, "in_pass_forge", return_value=mock.MagicMock()),
            mock.patch.object(drive, "production_pull_index", return_value=(None, None)),
            mock.patch.object(drive, "ordered_projects", return_value=["p"]),
            mock.patch.object(
                drive, "backfill_config_for_pass", return_value=(config, None)
            ) as for_pass,
            mock.patch.object(drive, "run_pass", return_value=7) as run_pass,
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, json=False, drive_verb=None))
        self.assertEqual(code, 7)
        for_pass.assert_called_once_with(registered, driven, host)
        self.assertIs(run_pass.call_args.kwargs["backfill_config"], config)
        self.assertEqual(run_pass.call_args.kwargs["operators"], {"owner/app": ["alice"]})
        self.assertEqual(run_pass.call_args.kwargs["max_unknown_passes"], 3)
        self.assertEqual(
            run_pass.call_args.kwargs["unknown_streak_path"],
            os.path.join(self.tmp.name, "drive-load-unknown.json"),
        )

    def test_plan_refuses_a_backfill_problem_with_exit_four(self):
        registered = [self.project()]
        driven = {"p": ["owner/app"]}
        host = self.host_settings()
        with (
            mock.patch.object(drive.board, "open_store", return_value=mock.MagicMock()),
            mock.patch.object(drive.settings, "load", return_value=host),
            mock.patch.object(
                drive,
                "production_plan_inputs",
                return_value=(self.plan_inputs(registered, driven), None, None),
            ),
            mock.patch.object(drive, "production_pull_index", return_value=(None, None)),
            mock.patch.object(
                drive, "backfill_config_for_pass", return_value=(None, "test disagreement")
            ) as for_pass,
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, json=False, drive_verb=None))
        self.assertEqual(code, 4)
        for_pass.assert_called_once_with(registered, driven, host)
        self.assertIn("test disagreement", self.err.getvalue())

    def test_claiming_refuses_a_backfill_problem_with_exit_four(self):
        registered = [self.project()]
        host = self.host_settings()
        with (
            mock.patch.object(drive.board, "open_store", return_value=mock.MagicMock()),
            mock.patch.object(drive.settings, "load", return_value=host),
            mock.patch.object(drive.projects, "load_all", return_value=registered),
            mock.patch.object(drivehub.syncli, "repo_operators", return_value=({}, None)),
            mock.patch.object(drive, "production_operators", return_value=(mock.MagicMock(), None)),
            mock.patch.object(drive, "shared_hold_label_problem", return_value=None),
            mock.patch.object(drive, "driven_repos", return_value=["owner/app"]),
            mock.patch.object(
                drive, "backfill_config_for_pass", return_value=(None, "test disagreement")
            ) as for_pass,
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, json=False, drive_verb=None))
        self.assertEqual(code, 4)
        for_pass.assert_called_once_with(registered, {"p": ["owner/app"]}, host)
        self.assertIn("test disagreement", self.err.getvalue())


class PlanPullIndexWiringTest(unittest.TestCase):
    """`cmd_drive --plan` gates on the shared pulls index, read-only.

    The plan builds its linked-pull map through the same
    `production_pull_index` resolver as the claiming pass and threads
    it into `run_pass`, so an open pull refuses the fresh start in
    both views. A pulls problem refuses with exit 4. The index builds
    with no store, so the listing revalidates against a pass-local
    memory etag map and the plan changes nothing.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-plan-pulls-")
        self.out, self.err = io.StringIO(), io.StringIO()
        self.old_state = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = self.tmp.name

    def tearDown(self):
        if self.old_state is None:
            del os.environ["KORAPY_STATE"]
        else:
            os.environ["KORAPY_STATE"] = self.old_state

    def project(self, name="p"):
        root = os.path.join(self.tmp.name, name)
        os.makedirs(root, exist_ok=True)
        return projects_mod.Project(name=name, unit_prefix=f"{name}-agent-", root=root)

    def host_settings(self):
        return settings.resolve(
            env={}, flags={"drive.max_starts_per_day": 50, "board.hold_label": "paused"}
        )

    def plan_inputs(self, registered, driven):
        return {
            "registered": registered,
            "resolved": {},
            "repo_map": {},
            "agent_states": {},
            "agent_tickets": {},
            "finished_for": {},
            "agent_roles": {},
            "review_reader": mock.MagicMock(),
            "live_units": frozenset(),
            "held_worktrees": {},
            "driven": driven,
        }

    def run_plan(self, **over):
        registered = [self.project()]
        driven = {"p": ["owner/app"]}
        host = self.host_settings()
        values = {
            "production_pull_index": (None, None),
            "run_code": 0,
        }
        values.update(over)
        with (
            mock.patch.object(drive.board, "open_store", return_value=mock.MagicMock()),
            mock.patch.object(drive.settings, "load", return_value=host),
            mock.patch.object(
                drive,
                "production_plan_inputs",
                return_value=(self.plan_inputs(registered, driven), None, None),
            ),
            mock.patch.object(drive, "production_load_inputs", return_value=(1.0, 1.2, 3)),
            mock.patch.object(drivehub, "in_pass_forge", return_value=mock.MagicMock()),
            mock.patch.object(
                drive, "production_pull_index", return_value=values["production_pull_index"]
            ) as pull_index,
            mock.patch.object(drive, "ordered_projects", return_value=["p"]),
            mock.patch.object(
                drive, "backfill_config_for_pass", return_value=(mock.MagicMock(), None)
            ),
            mock.patch.object(drive, "run_pass", return_value=values["run_code"]) as run_pass,
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, json=False, drive_verb=None))
        return code, pull_index, run_pass, registered

    def test_plan_threads_a_non_none_pull_index(self):
        sentinel = object()
        code, pull_index, run_pass, registered = self.run_plan(
            production_pull_index=(sentinel, None)
        )
        self.assertEqual(code, 0)
        pull_index.assert_called_once()
        args, kwargs = pull_index.call_args
        self.assertEqual(list(args[0]), registered)
        self.assertNotIn("store", kwargs)
        self.assertIs(run_pass.call_args.kwargs["index_for"], sentinel)

    def test_plan_pull_problem_is_exit_four(self):
        code, _pull_index, _run_pass, _registered = self.run_plan(
            production_pull_index=(None, "test pulls problem")
        )
        self.assertEqual(code, 4)
        self.assertIn("test pulls problem", self.err.getvalue())


class ProductionPullIndexTest(unittest.TestCase):
    """`production_pull_index` maps every build failure to a problem string."""

    def project(self, name="p"):
        root = os.path.join(tempfile.gettempdir(), "korapy-drive-pulls", name)
        return projects_mod.Project(name=name, unit_prefix=f"{name}-agent-", root=root)

    def test_settings_error_is_a_problem(self):
        registered = [self.project()]
        with mock.patch.object(
            drive.settings,
            "repo_names",
            side_effect=settings.SettingsError("test settings problem"),
        ):
            index_for, problem = drive.production_pull_index(registered, {})
        self.assertIsNone(index_for)
        self.assertIn("test settings problem", problem)

    def test_missing_resolved_entries_is_a_problem(self):
        registered = [self.project()]
        with mock.patch.object(drive.settings, "repo_names", return_value=["app"]):
            index_for, problem = drive.production_pull_index(registered, {})
        self.assertIsNone(index_for)
        self.assertIn("has no resolved entries", problem)

    def test_tracker_problem_is_a_problem(self):
        registered = [self.project()]
        resolved = {registered[0].root: {"app": ("owner/app", ["operator"])}}
        with (
            mock.patch.object(drive.settings, "repo_names", return_value=["app"]),
            mock.patch.object(
                drive.trackers, "production_trackers", return_value=({}, "test tracker problem")
            ),
        ):
            index_for, problem = drive.production_pull_index(registered, resolved)
        self.assertIsNone(index_for)
        self.assertIn("test tracker problem", problem)

    def test_success_returns_a_callable_index(self):
        registered = [self.project()]
        resolved = {registered[0].root: {"app": ("owner/app", ["operator"])}}
        entry = mock.Mock()
        entry.tracker_repo = "owner/app"
        with (
            mock.patch.object(drive.settings, "repo_names", return_value=["app"]),
            mock.patch.object(
                drive.trackers,
                "production_trackers",
                return_value=({"app": entry}, None),
            ),
        ):
            index_for, problem = drive.production_pull_index(registered, resolved)
        self.assertIsNone(problem)
        self.assertTrue(callable(index_for))
        found, calls, complete = index_for("unknown-repo", object())
        self.assertEqual((found, calls, complete), ({}, 0, True))


class BlindStreakWiringTest(unittest.TestCase):
    """The pass records its load reading and gates on the blind run.

    The claiming pass extends the streak file once per pass and the
    gate refuses past the limit; a plan reads the file and never
    writes, so `drive --plan` names the same blind-sensor refusal the
    next claiming pass would report. A readable load clears the run.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-blind-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)
        self.streak = os.path.join(self.tmp.name, "streak.json")

    def run_pass(self, store, plan, **fields):
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=plan,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            unknown_streak_path=self.streak,
            max_unknown_passes=3,
            tracker_factory=lambda repo: FakeTracker(),
            stale_after=10**12,
            launcher=None,
            **fields,
        )
        return code, out.getvalue(), err.getvalue()

    def test_plan_names_the_blind_refusal_without_writing(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 2)
        _code, out, _err = self.run_pass(store, plan=True, load_per_cpu=None)
        self.assertIn("blue app#7: skip", out)
        self.assertIn("unreadable for 3 consecutive passes", out)
        self.assertEqual(drive.load_unknown_streak(self.streak), 2)

    def test_claiming_records_a_blind_reading(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        self.run_pass(store, plan=False, load_per_cpu=None)
        self.assertEqual(drive.load_unknown_streak(self.streak), 1)

    def test_claiming_a_readable_load_clears_the_run(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 2)
        self.run_pass(store, plan=False, load_per_cpu=0.4)
        self.assertEqual(drive.load_unknown_streak(self.streak), 0)

    def test_a_blind_claiming_pass_past_the_limit_skips_fresh_starts(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 2)
        _code, out, _err = self.run_pass(store, plan=False, load_per_cpu=None)
        self.assertIn("blue app#7: skip", out)
        self.assertIn("unreadable for 3 consecutive passes", out)
        self.assertEqual(drive.load_unknown_streak(self.streak), 3)

    def test_hard_pause_leaves_the_streak_untouched(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 1)
        hard_pause = os.path.join(self.tmp.name, "drive.pause.hard")
        with open(hard_pause, "w", encoding="utf-8") as handle:
            handle.write("protect the budget\n")
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            unknown_streak_path=self.streak,
            max_unknown_passes=3,
            tracker_factory=lambda repo: FakeTracker(),
            stale_after=10**12,
            launcher=None,
            load_per_cpu=None,
            hard_pause_path=hard_pause,
        )
        self.assertEqual(code, 0)
        self.assertIn("hard paused", err.getvalue())
        self.assertEqual(drive.load_unknown_streak(self.streak), 1)

    def test_soft_pause_leaves_the_streak_untouched(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 1)
        soft_pause = os.path.join(self.tmp.name, "drive.pause")
        with open(soft_pause, "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            unknown_streak_path=self.streak,
            max_unknown_passes=3,
            tracker_factory=lambda repo: FakeTracker(),
            stale_after=10**12,
            launcher=None,
            load_per_cpu=None,
            pause_path=soft_pause,
        )
        self.assertEqual(code, 1)
        self.assertIn("paused", err.getvalue())
        self.assertEqual(drive.load_unknown_streak(self.streak), 1)

    def test_lock_contention_leaves_the_streak_untouched(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        drive.save_unknown_streak(self.streak, 1)
        with open(self.lock, "w") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            _code, _out, err = self.run_pass(store, plan=False, load_per_cpu=None)
        self.assertIn("already running", err)
        self.assertEqual(drive.load_unknown_streak(self.streak), 1)

    def test_an_unwritable_streak_still_gates_from_memory(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        unwritable = os.path.join(self.tmp.name, "streak-dir")
        os.makedirs(unwritable)
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=[("blue", [("app", 7, "start")])],
            policy_dir=self.policies,
            unknown_streak_path=unwritable,
            max_unknown_passes=1,
            tracker_factory=lambda repo: FakeTracker(),
            stale_after=10**12,
            launcher=None,
            load_per_cpu=None,
        )
        self.assertEqual(code, 0)
        self.assertIn("cannot record the load streak", err.getvalue())
        self.assertIn("blue app#7: skip", out.getvalue())
        self.assertIn("unreadable for 1 consecutive passes", out.getvalue())


class UnreadableListingTest(unittest.TestCase):
    """A store whose repo listing cannot be read fails the pass cleanly.

    `sync_all` reports one store line instead of raising, and both the
    plan and the claiming pass exit 4 naming the problem.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-listing-")
        self.out, self.err = io.StringIO(), io.StringIO()

    def run_pass(self, plan, problem):
        store = UnreadableListingStore(problem)
        fields = {}
        if not plan:
            fields["tracker_factory"] = lambda repo: FakeTracker()
        code = hermetic_pass(
            store,
            os.path.join(self.tmp.name, "drive.lock"),
            self.out,
            self.err,
            plan=plan,
            **fields,
        )
        return code

    def test_plan_with_an_unreadable_listing_is_exit_four(self):
        code = self.run_pass(plan=True, problem=board.StoreError("test listing unreadable"))
        self.assertEqual(code, 4)
        self.assertIn("korapy drive: test listing unreadable", self.err.getvalue())

    def test_claiming_with_an_unreadable_listing_is_exit_four(self):
        code = self.run_pass(plan=False, problem=board.StoreError("test listing unreadable"))
        self.assertEqual(code, 4)
        self.assertIn(
            "korapy drive: store repo listing unreadable: test listing unreadable",
            self.err.getvalue(),
        )


class BoardKeptLineTest(unittest.TestCase):
    """The pass prints one board line when the step changed or found drift.

    A pass that adopted a card or still sees drift verdicts names the
    counts on stderr, so the journal shows the board being kept; a
    quiet pass prints no board line at all. Fakes only: a scripted
    board tracker plus a temporary store, through the hermetic pass.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-boardline-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.out, self.err = io.StringIO(), io.StringIO()

    def drive_pass(self, store, fake):
        return hermetic_pass(
            store,
            self.lock,
            self.out,
            self.err,
            plan=False,
            tracker_factory=lambda repo: fake,
        )

    def test_changed_board_step_prints_one_line(self):
        store = stored(self.db, [("example/demo", 7, "open"), ("example/demo", 8, "open")])
        self.addCleanup(store.close)
        fake = AdoptingBoardTracker(
            items=[reading(repo="example/demo", number=7, updated_at=2000.0)],
            board_items=[reading(repo="example/demo", number=7, updated_at=2000.0)],
            adopt_report=tracker.BoardAdopt(("example/demo#8",), (), (), None),
        )
        code = self.drive_pass(store, fake)
        self.assertEqual(code, drive.OK)
        self.assertIn(
            "korapy drive: board kept: 1 added, drift remaining: 1",
            self.err.getvalue(),
        )

    def test_quiet_board_step_prints_no_line(self):
        store = stored(self.db, [("example/demo", 7, "open")])
        self.addCleanup(store.close)
        fake = AdoptingBoardTracker(
            items=[reading(repo="example/demo", number=7, updated_at=2000.0)],
            board_items=[reading(repo="example/demo", number=7, updated_at=2000.0)],
            adopt_report=tracker.BoardAdopt((), (), (), None),
        )
        code = self.drive_pass(store, fake)
        self.assertEqual(code, drive.OK)
        self.assertNotIn("board kept", self.err.getvalue())


class HoldLabelWiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-hold-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def test_a_passed_hold_label_skips_the_host_defaults(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            drive, "_default_host_inputs", side_effect=AssertionError("must not resolve")
        ):
            code = hermetic_pass(
                store,
                self.lock,
                out,
                err,
                found=[("blue", [("app", 7, "start")])],
                policy_dir=self.policies,
            )
        self.assertEqual(code, 0)

    def passing_cmd(self, plan):
        seen = {}
        launcher_seen = {}
        built = {
            "stuck": mock.MagicMock(return_value=({}, 600.0, {})),
            "finished": mock.MagicMock(return_value={}),
            "orphan": mock.MagicMock(return_value=(set(), set(), 3600.0)),
        }

        def fake_run_pass(**kwargs):
            seen.update(kwargs)
            return 0

        store = mock.MagicMock()
        host_settings = settings.resolve(
            env={}, flags={"drive.max_starts_per_day": 50, "board.hold_label": "paused"}
        )
        old = os.environ.get("KORAPY_STATE")
        os.environ["KORAPY_STATE"] = self.tmp.name
        try:
            with (
                mock.patch.object(drive.board, "open_store", return_value=store),
                mock.patch.object(drive.settings, "load", return_value=host_settings) as loaded,
                mock.patch.object(drive.projects, "load_all", return_value=[]),
                mock.patch.object(
                    drive, "production_repo_maps", return_value={"blue": {"app": "acme/app"}}
                ) as built_map,
                mock.patch.object(drive, "production_stuck_inputs", built["stuck"]),
                mock.patch.object(drive, "production_finished_for", built["finished"]),
                mock.patch.object(drive, "production_agent_roles", return_value={}),
                mock.patch.object(drive, "production_orphan_inputs", built["orphan"]),
                mock.patch.object(drive, "production_operators", return_value=({}, None)),
                mock.patch.object(
                    drive,
                    "production_launcher",
                    side_effect=lambda *args, **kwargs: launcher_seen.update(kwargs),
                ),
                mock.patch.object(drive, "production_stopper", return_value=None),
                mock.patch.object(dashboardapi, "production_installed", return_value=False),
                mock.patch.object(drive, "run_pass", side_effect=fake_run_pass),
            ):
                code = drivehub.cmd_drive(argparse.Namespace(plan=plan, drive_verb=None))
        finally:
            if old is None:
                del os.environ["KORAPY_STATE"]
            else:
                os.environ["KORAPY_STATE"] = old
        return code, seen, launcher_seen, loaded, built, built_map

    def test_a_plan_reads_the_hold_label_once_and_passes_it_in(self):
        code, seen, _, loaded, _, _ = self.passing_cmd(plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("hold_label"), "paused")
        self.assertEqual(seen.get("agent_tickets"), {})
        self.assertEqual(seen.get("live_units"), set())
        self.assertEqual(loaded.call_count, 1)

    def test_a_claiming_pass_reads_the_hold_label_once_and_passes_it_in(self):
        code, seen, launcher_seen, loaded, _, _ = self.passing_cmd(plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("hold_label"), "paused")
        self.assertEqual(seen.get("agent_tickets"), {})
        self.assertEqual(launcher_seen.get("hold_label"), "paused")
        self.assertEqual(launcher_seen.get("hold_labels"), {})
        self.assertEqual(loaded.call_count, 1)

    def test_a_claiming_pass_reads_max_starts_from_the_resolved_settings(self):
        code, seen, _, _, _, _ = self.passing_cmd(plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("max_starts"), 50)

    def test_a_plan_builds_one_repo_map_and_threads_it_to_every_builder(self):
        code, seen, _, _, built, built_map = self.passing_cmd(plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("repo_map"), {"blue": {"app": "acme/app"}})
        self.assertEqual(built_map.call_count, 1)
        for name in ("stuck", "finished", "orphan"):
            self.assertEqual(
                built[name].call_args.kwargs.get("mapping"), {"blue": {"app": "acme/app"}}, name
            )

    def test_the_plan_pass_reads_the_same_projects_the_map_was_built_from(self):
        code, seen, _, _, _, _ = self.passing_cmd(plan=True)
        self.assertEqual(code, 0)
        self.assertEqual(seen["projects_fn"](), [])

    def test_a_claiming_pass_threads_the_same_map_into_the_pass(self):
        code, seen, _, _, _, built_map = self.passing_cmd(plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(seen.get("repo_map"), {"blue": {"app": "acme/app"}})
        self.assertEqual(built_map.call_count, 1)

    def test_a_claiming_pass_reads_the_same_projects_the_map_was_built_from(self):
        code, seen, _, _, _, _ = self.passing_cmd(plan=False)
        self.assertEqual(code, 0)
        self.assertEqual(seen["projects_fn"](), [])

    def test_a_plan_refuses_a_shared_hold_label_disagreement(self):
        problem = (
            'tracker repo "acme/app" uses different board.hold_label values '
            'in projects "blue" ("paused") and "green" ("hold"): '
            "make board.hold_label agree"
        )
        with mock.patch.object(drive, "shared_hold_label_problem", return_value=problem):
            code, _, _, _, _, _ = self.passing_cmd(plan=True)
        self.assertEqual(code, drive.USAGE)

    def test_a_claiming_pass_refuses_a_shared_hold_label_disagreement(self):
        problem = (
            'tracker repo "acme/app" uses different board.hold_label values '
            'in projects "blue" ("paused") and "green" ("hold"): '
            "make board.hold_label agree"
        )
        with mock.patch.object(drive, "shared_hold_label_problem", return_value=problem):
            code, _, _, _, _, _ = self.passing_cmd(plan=False)
        self.assertEqual(code, drive.USAGE)


class OperatorWiringTest(unittest.TestCase):
    """Both drive entry points refuse clashing operators on one tracker.

    Two registered projects share one tracker repo with different
    `tracker.operators`: the plan pre-check and the live-path
    disagreement branch each return `drive.USAGE`, naming both
    projects and the repo, instead of proceeding with `operators`
    unset. Real registry and project files; explicit `tracker.repo`
    entries so no git spawn is needed.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-ops-")
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.state)
        self._write_project("blue", ["bot"])
        self._write_project("green", ["other"])
        self.out, self.err = io.StringIO(), io.StringIO()

    def _write_project(self, name, operators):
        root = os.path.join(self.tmp.name, f"ops-{name}")
        os.makedirs(root, exist_ok=True)
        rendered = "[" + ", ".join(f'"{login}"' for login in operators) + "]"
        with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n'
                f"tracker.operators = {rendered}\n"
            )
        with open(
            os.path.join(self.config, "projects.d", f"{name}.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(f"name = {name!r}\nunit_prefix = {name + '-agent-'!r}\nroot = {root!r}\n")

    def run_cmd(self, plan):
        env = {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(drivehub.sys, "stdout", self.out),
            mock.patch.object(drivehub.sys, "stderr", self.err),
        ):
            return drivehub.cmd_drive(argparse.Namespace(plan=plan, drive_verb=None))

    def test_a_plan_refuses_clashing_operators_on_one_tracker(self):
        self.assertEqual(self.run_cmd(plan=True), drive.USAGE)
        message = self.err.getvalue()
        self.assertIn("blue", message)
        self.assertIn("green", message)
        self.assertIn("acme/app", message)

    def test_a_claiming_pass_refuses_clashing_operators_on_one_tracker(self):
        self.assertEqual(self.run_cmd(plan=False), drive.USAGE)
        message = self.err.getvalue()
        self.assertIn("blue", message)
        self.assertIn("green", message)
        self.assertIn("acme/app", message)


class ClaimingPassResolvesOnceTest(unittest.TestCase):
    """The claiming pass resolves short-to-tracker once per root and shares it.

    One `repo_operators` call per registered root feeds the string
    map, the operators and the tracker factory, so a config edit
    between the builds cannot leave the factory without the map's
    repo: the factory serves every repo the map names.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-once-")
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        self.root = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.root)
        with open(os.path.join(self.root, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n')
        with open(
            os.path.join(self.config, "projects.d", "blue.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(f"name = 'blue'\nunit_prefix = 'blue-agent-'\nroot = {self.root!r}\n")
        store = stored(os.path.join(self.state, "board.sqlite"), [])
        store.close()
        self.seen = {}
        self.out, self.err = io.StringIO(), io.StringIO()
        env = {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        self._env_patch = mock.patch.dict(os.environ, env)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_one_resolution_feeds_the_map_the_operators_and_the_factory(self):
        real_operators = syncli.repo_operators
        calls = []

        def counting(root, names, git):
            calls.append(root)
            return real_operators(root, names, git)

        def fake_run_pass(**kwargs):
            self.seen.update(kwargs)
            return 0

        with (
            mock.patch.object(syncli, "repo_operators", side_effect=counting),
            mock.patch.object(drive, "production_stuck_inputs", return_value=({}, 600.0, {})),
            mock.patch.object(drive, "production_finished_for", return_value={}),
            mock.patch.object(drive, "production_agent_roles", return_value={}),
            mock.patch.object(
                drive, "production_orphan_inputs", return_value=(set(), set(), 3600.0)
            ),
            mock.patch.object(drive, "production_launcher", return_value=mock.MagicMock()),
            mock.patch.object(drive, "production_stopper", return_value=None),
            mock.patch.object(dashboardapi, "production_installed", return_value=False),
            mock.patch.object(drive, "run_pass", side_effect=fake_run_pass),
            mock.patch.object(drive.sys, "stdout", self.out),
            mock.patch.object(drive.sys, "stderr", self.err),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=False, drive_verb=None))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [self.root])
        self.assertEqual(self.seen.get("repo_map"), {"blue": {"app": "acme/app"}})
        self.assertEqual(self.seen.get("operators"), {"acme/app": ["acme"]})
        factory = self.seen.get("tracker_factory")
        self.assertIsNotNone(factory)
        assert factory is not None
        for shorts in self.seen["repo_map"].values():
            for repo in shorts.values():
                self.assertIsNotNone(factory(repo))


class DriveSyncExitTest(unittest.TestCase):
    """The claiming pass buckets sync failures: corrupt rows exit 4."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-sync-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")

    def test_corrupt_row_exits_4_naming_the_row(self):
        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        raw = sqlite3.connect(self.db)
        try:
            raw.execute(
                "UPDATE items SET extra=? WHERE repo=? AND number=?",
                ("{{{broken", "acme/app", 7),
            )
            raw.commit()
        finally:
            raw.close()
        table = {
            "acme/app": FakeTracker([]),
            "acme/api": FakeTracker([reading(repo="acme/api", number=2, updated_at=2000.0)]),
        }
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=table.__getitem__,
            now=2000.0,
        )
        self.assertEqual(code, 4)
        self.assertIn("acme/app#7", err.getvalue())

    def test_broken_schema_age_setting_exits_4(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        table = {"acme/app": AdoptingBoardTracker([])}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            code = hermetic_pass(
                store,
                self.lock,
                out,
                err,
                plan=False,
                tracker_factory=table.__getitem__,
                now=2000.0,
            )
        self.assertEqual(code, 4)
        self.assertIn("KORAPY_BOARD_SCHEMA_MAX_AGE_S", err.getvalue())

    def test_refused_only_sync_exits_1(self):
        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)

        class RejectingTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=lambda repo: RejectingTracker([]),
            now=2000.0,
        )
        self.assertEqual(code, 1)
        self.assertIn("tracker rejected", err.getvalue())

    def test_refused_plus_outage_exits_3(self):
        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)

        class MixedTracker(FakeTracker):
            def changes(self, repo, cursor):
                if repo == "acme/app":
                    raise tracker.TrackerRejected("tracker rejected: Validation Failed (HTTP 422)")
                raise tracker.TrackerError("connection refused")

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=lambda repo: MixedTracker([]),
            now=2000.0,
        )
        self.assertEqual(code, 3)
        self.assertIn("tracker rejected", err.getvalue())
        self.assertIn("connection refused", err.getvalue())


class RestBudgetPassTest(unittest.TestCase):
    """The pass prints its REST spend and stops early past the cap."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-drive-rest-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")

    def test_pass_prints_its_rest_spend(self):
        from korapy import trackers

        store = stored(self.db, [("acme/app", 7, "open")])
        self.addCleanup(store.close)
        table = {
            "acme/app": FakeTracker([reading(repo="acme/app", number=7, updated_at=2000.0)]),
        }
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=table.__getitem__,
            now=2000.0,
            rest_budget=trackers.RestBudget(300),
        )
        self.assertEqual(code, 0)
        self.assertIn("REST spend", err.getvalue())

    def test_spent_budget_stops_sync_but_finishes_the_pass(self):
        from korapy import trackers

        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)

        class SpentTracker(FakeTracker):
            def changes(self, repo, cursor):
                raise trackers.RestBudgetSpent("rest budget spent (cap 1)")

        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=lambda repo: SpentTracker([]),
            now=2000.0,
            rest_budget=trackers.RestBudget(1),
        )
        self.assertEqual(code, 3)
        self.assertIn("rest budget spent", err.getvalue())

    def test_fully_skipped_pass_exits_1_not_0(self):
        from korapy import trackers

        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        budget = trackers.RestBudget(1)
        budget.wrap(lambda args: "{}")(["api", "repos/acme/app/issues"])
        self.assertTrue(budget.exhausted)
        table = {
            "acme/app": FakeTracker([reading(repo="acme/app", number=7, updated_at=2000.0)]),
            "acme/api": FakeTracker([reading(repo="acme/api", number=2, updated_at=2000.0)]),
        }
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            tracker_factory=table.__getitem__,
            now=2000.0,
            rest_budget=budget,
        )
        self.assertEqual(code, 1)
        self.assertIn("rest budget spent", err.getvalue())

    def test_fully_skipped_sliced_pass_exits_1(self):
        from korapy import trackers

        store = stored(self.db, [("acme/app", 7, "open"), ("acme/api", 2, "open")])
        self.addCleanup(store.close)
        budgets = {"blue": trackers.RestBudget(1, project="blue")}
        budgets["blue"].wrap(lambda args: "{}")(["api", "repos/acme/app/issues"])
        self.assertTrue(budgets["blue"].exhausted)
        table = {
            "acme/app": FakeTracker([reading(repo="acme/app", number=7, updated_at=2000.0)]),
            "acme/api": FakeTracker([reading(repo="acme/api", number=2, updated_at=2000.0)]),
        }
        out, err = io.StringIO(), io.StringIO()
        code = hermetic_pass(
            store,
            self.lock,
            out,
            err,
            plan=False,
            found=(),
            tracker_factory=table.__getitem__,
            now=2000.0,
            driven={"blue": frozenset({"acme/app", "acme/api"})},
            project_order=["blue"],
            project_budgets=budgets,
        )
        self.assertEqual(code, 1)
        self.assertIn("REST spend", err.getvalue())


OPS_TOML = (
    '[[repo]]\nname = "acme"\nclone.path = "main"\n'
    "[hygiene.acme-builds]\n"
    'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
    'path = "builds"\nselector = "worktree"\n'
    'owner = "worktree"\ntemplate = "build-{worktree}"\n'
)

IMAGE_OPS_TOML = (
    OPS_TOML + "[hygiene.acme-dev]\n"
    'repo = "acme"\nkind = "image"\n'
    'prefix = "acme-dev"\nselector = "unreferenced"\nolder_than_days = 3\n'
    'tag_script = "bin/acme-tags"\n'
)

NOW = 1_700_000_000.0
HOUR = 3600


def finished_entry(repo, number, ended_ago=100):
    return {
        "id": f"agent-{repo}-{number}",
        "started_at": NOW - 2000,
        "last_seen": NOW - 2000,
        "ended_at": NOW - ended_ago,
        "ticket": {"repo": repo, "number": number},
    }


def dir_entry(path, *, mtime, size=100):
    return argparse.Namespace(path=path, mtime=mtime, size=size, is_symlink=False, realpath=path)


def empty_listing():
    return argparse.Namespace(pairs=(), mains=(), notes=(), failed=False)


class ReclaimSweepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-reclaim-")
        self.cache = os.path.join(self.tmp.name, "cache")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.cache)
        os.makedirs(self.state)
        self.env = {"KORAPY_CACHE": self.cache, "KORAPY_STATE": self.state}

    def write_ops(self, text=OPS_TOML):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        return ops

    def old_build_dir(self, name="build-1102-slug", size=128):
        target = os.path.join(self.cache, "builds", name)
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "wb") as handle:
            handle.write(b"z" * size)
        old = NOW - 9 * HOUR
        for root, dirs, files in os.walk(target):
            for entry in dirs + files:
                os.utime(os.path.join(root, entry), (old, old))
            os.utime(root, (old, old))
        return target

    def sweep(self, ops, **overrides):
        removed = []
        seen_roots = []

        def make_remove(roots):
            seen_roots.append(list(roots))

            def remove(path):
                removed.append(path)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)

            return remove

        values = {
            "now": NOW,
            "max_paths": 25,
            "make_remove": make_remove,
            "remove_image": removed.append,
            "scan": lambda root: [],
            "list_images": lambda prefix: [],
            "list_containers": lambda: [],
            "resolve_tags": lambda script, checkouts: set(),
            "entries": [],
            "live": set(),
            "list_worktrees": lambda root, setting: empty_listing(),
            "worktrees_setting": ".worktrees/",
            "env": self.env,
        }
        values.update(overrides)
        outcome = drive.reclaim_sweep([ops], **values)
        return outcome, removed, seen_roots

    def test_due_triggers(self):
        self.assertTrue(drive.reclaim_due(now=NOW, finished=True, last_sweep=NOW, every_s=1))
        self.assertTrue(drive.reclaim_due(now=NOW, finished=False, last_sweep=None, every_s=1))
        self.assertTrue(drive.reclaim_due(now=NOW, finished=False, last_sweep=NOW - 10, every_s=10))
        self.assertFalse(drive.reclaim_due(now=NOW, finished=False, last_sweep=NOW - 9, every_s=10))
        self.assertTrue(drive.reclaim_due(now=NOW, finished=False, last_sweep=NOW, every_s=0))

    def test_stamp_round_trip(self):
        path = os.path.join(self.state, "reclaim.json")
        self.assertIsNone(drive.load_reclaim_stamp(path))
        drive.save_reclaim_stamp(path, now=NOW)
        self.assertEqual(drive.load_reclaim_stamp(path), NOW)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("not json")
        self.assertIsNone(drive.load_reclaim_stamp(path))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write('{"last_sweep": true}')
        self.assertIsNone(drive.load_reclaim_stamp(path))

    def test_done_ticket_build_dir_is_removed(self):
        target = self.old_build_dir()
        outcome, removed, seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [target])
        self.assertFalse(os.path.exists(target))
        self.assertEqual(len(seen), 1)

    def test_sweep_keeps_a_row_whose_ticket_went_live_before_apply(self):
        target = self.old_build_dir()
        live_calls = []

        def live_fn():
            live_calls.append(1)
            return {("acme", 1102)}

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            live=set(),
            live_fn=live_fn,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertEqual(live_calls, [1])
        self.assertTrue(
            any("live unit" in reason for _path, reason in outcome.kept),
            f"no live-unit keep: {outcome.kept}",
        )

    def test_sweep_keeps_a_row_whose_entry_reopened_before_apply(self):
        target = self.old_build_dir()
        entries_calls = []

        def entries_fn():
            entries_calls.append(1)
            return [
                {
                    "id": "agent-acme-1102",
                    "started_at": NOW - 10,
                    "last_seen": NOW,
                    "ticket": {"repo": "acme", "number": 1102},
                }
            ]

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            entries_fn=entries_fn,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertEqual(entries_calls, [1])
        self.assertTrue(
            any("still open" in reason for _path, reason in outcome.kept),
            f"no still-open keep: {outcome.kept}",
        )

    def test_sweep_keeps_a_row_whose_worktree_reappeared_before_apply(self):
        target = self.old_build_dir()
        wt_path = os.path.join(self.tmp.name, "1102-slug")
        listing_calls = []

        def list_worktrees(root, setting):
            listing_calls.append(1)
            if len(listing_calls) == 1:
                return empty_listing()
            return argparse.Namespace(pairs=((wt_path, "acme"),), mains=(), notes=(), failed=False)

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[],
            list_worktrees=list_worktrees,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertEqual(len(listing_calls), 2)
        self.assertTrue(
            any("no registry entry" in reason for _path, reason in outcome.kept),
            f"no reappeared-worktree keep: {outcome.kept}",
        )

    def test_sweep_keeps_rows_when_the_apply_listing_fails(self):
        target = self.old_build_dir()
        listing_calls = []

        def list_worktrees(root, setting):
            listing_calls.append(1)
            if len(listing_calls) == 1:
                return empty_listing()
            return argparse.Namespace(pairs=(), mains=(), notes=(), failed=True)

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            list_worktrees=list_worktrees,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertEqual(len(listing_calls), 2)
        self.assertTrue(
            any("worktree listing failed" in reason for _path, reason in outcome.kept),
            f"no failed-listing keep: {outcome.kept}",
        )

    def test_sweep_apply_with_unreadable_registry_reread_keeps_everything(self):
        target = self.old_build_dir()
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            entries_fn=lambda: None,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertTrue(
            any("unreadable at apply" in reason for _path, reason in outcome.kept),
            f"no unreadable-reread keep: {outcome.kept}",
        )

    def test_sweep_apply_with_raising_registry_reread_keeps_everything(self):
        target = self.old_build_dir()

        def entries_fn():
            raise OSError("registry dir unreadable")

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            entries_fn=entries_fn,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertTrue(
            any("unreadable at apply" in reason for _path, reason in outcome.kept),
            f"no raising-reread keep: {outcome.kept}",
        )

    def test_sweep_apply_with_raising_live_reread_keeps_the_row(self):
        target = self.old_build_dir()

        def live_fn():
            raise OSError("units unreadable")

        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            live_fn=live_fn,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertTrue(
            any("live listing failed" in reason for _path, reason in outcome.kept),
            f"no raising-live-reread keep: {outcome.kept}",
        )

    def test_bound_applies_largest_first(self):
        big = self.old_build_dir("build-1102-big", size=512)
        small = self.old_build_dir("build-1103-small", size=64)
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            max_paths=1,
            scan=lambda root: [
                dir_entry(big, mtime=NOW - 9 * HOUR, size=512),
                dir_entry(small, mtime=NOW - 9 * HOUR, size=64),
            ],
            entries=[finished_entry("acme", 1102), finished_entry("acme", 1103)],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [big])
        self.assertTrue(os.path.exists(small))

    def test_open_ticket_is_kept(self):
        target = self.old_build_dir()
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[
                {
                    "id": "agent-acme-1102",
                    "started_at": NOW - 10,
                    "last_seen": NOW,
                    "ticket": {"repo": "acme", "number": 1102},
                }
            ],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))

    def test_shared_cache_is_never_matched(self):
        target = self.old_build_dir("shared-cache")
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))

    def test_bad_root_is_skipped_with_a_note_while_good_roots_sweep(self):
        good = self.old_build_dir()
        bad = self.write_ops('[hygiene.x]\nrepo = "acme"\nkind = "dir"\n')
        outcome, removed, _seen = self.sweep(
            bad,
            scan=lambda root: [],
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(any("reclaim skipped" in note for note in outcome.notes))
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(good, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertEqual(removed, [good])

    def test_zero_max_paths_disables_without_sweeping(self):
        target = self.old_build_dir()
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            max_paths=0,
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertFalse(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))

    def test_missing_entries_skips_fail_closed(self):
        target = self.old_build_dir()
        outcome, removed, _seen = self.sweep(
            self.write_ops(),
            scan=lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=None,
        )
        self.assertFalse(outcome.swept)
        self.assertEqual(removed, [])

    def test_remove_seam_is_required(self):
        params = inspect.signature(drive.reclaim_sweep).parameters
        self.assertIn("make_remove", params)
        self.assertIs(params["make_remove"].default, inspect.Parameter.empty)

    def test_remove_image_seam_is_required(self):
        params = inspect.signature(drive.reclaim_sweep).parameters
        self.assertIn("remove_image", params)
        self.assertIs(params["remove_image"].default, inspect.Parameter.empty)

    def test_missing_image_seams_refuse_loudly(self):
        ops = self.write_ops(IMAGE_OPS_TOML)
        with self.assertRaisesRegex(settings.SettingsError, "acme-dev"):
            drive.reclaim_sweep(
                [ops],
                now=NOW,
                max_paths=25,
                make_remove=lambda roots: lambda path: None,
                remove_image=lambda image_id: None,
                scan=lambda root: [],
                list_images=None,
                list_containers=None,
                entries=[],
                live=set(),
                list_worktrees=lambda root, setting: empty_listing(),
                worktrees_setting=".worktrees/",
                env=self.env,
            )

    def test_unreferenced_image_is_removed_through_remove_image(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [image_id])

    def test_referenced_image_is_kept(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [
                hygiene.ContainerEntry(image=f"sha256:{image_id}", name="dev-box")
            ],
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])

    def test_sweep_orders_dirs_before_images_within_the_bound(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        small = self.old_build_dir("build-1102-small", size=64)
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            max_paths=1,
            scan=lambda root: [dir_entry(small, mtime=NOW - 9 * HOUR, size=64)],
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [small])
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            max_paths=2,
            scan=lambda root: [dir_entry(small, mtime=NOW - 9 * HOUR, size=64)],
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [small, image_id])

    def test_live_tagged_image_is_kept(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: {"acme-dev:aa00001"},
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])

    def test_unresolvable_tags_keep_every_image(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: None,
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(removed, [])
        self.assertTrue(any("tag script unreadable" in note for note in outcome.notes))

    def test_missing_tag_seam_refuses_naming_the_rule(self):
        with self.assertRaisesRegex(settings.SettingsError, "acme-dev"):
            self.sweep(
                self.write_ops(IMAGE_OPS_TOML),
                list_images=lambda prefix: [],
                list_containers=lambda: [],
                resolve_tags=None,
                entries=[],
            )

    def test_apply_recomputes_live_tags_before_removing(self):
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        images = [
            hygiene.ImageEntry(
                repository="acme-dev",
                tag="aa00001",
                id=image_id,
                created=NOW - 8 * 24 * HOUR,
                size=2_000_000_000,
            )
        ]
        seen = []

        def resolve_tags(script, checkouts):
            seen.append(list(checkouts))
            if len(seen) == 1:
                return set()
            return {"acme-dev:aa00001"}

        outcome, removed, _seen = self.sweep(
            self.write_ops(IMAGE_OPS_TOML),
            list_images=lambda prefix: list(images),
            list_containers=lambda: [],
            resolve_tags=resolve_tags,
            entries=[],
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(len(seen), 2)
        self.assertEqual(removed, [])
        self.assertTrue(
            any("is live" in reason for _path, reason in outcome.kept),
            f"no live-tag keep: {outcome.kept}",
        )

    def test_roots_sharing_ground_are_all_skipped(self):
        first = os.path.join(self.tmp.name, "ops-a")
        second = os.path.join(self.tmp.name, "ops-b")
        for ops in (first, second):
            os.makedirs(ops, exist_ok=True)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write(OPS_TOML)
        outcome = drive.reclaim_sweep(
            [first, second],
            now=NOW,
            max_paths=25,
            make_remove=lambda roots: lambda path: None,
            remove_image=lambda image_id: None,
            scan=lambda root: [],
            list_images=lambda prefix: [],
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: set(),
            entries=[],
            live=set(),
            list_worktrees=lambda root, setting: empty_listing(),
            worktrees_setting=".worktrees/",
            env=self.env,
        )
        self.assertTrue(outcome.swept)
        self.assertEqual(outcome.removed, [])
        self.assertTrue(any("overlaps" in note for note in outcome.notes))


class ManualReclaimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-manual-reclaim-")
        self.cache = os.path.join(self.tmp.name, "cache")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.cache)
        os.makedirs(self.state)
        self.env = {"KORAPY_CACHE": self.cache, "KORAPY_STATE": self.state}
        self.stamp = os.path.join(self.state, "drive-reclaim.json")

    def write_ops(self, text=OPS_TOML):
        ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        return ops

    def old_build_dir(self, name="build-1102-slug", size=128):
        target = os.path.join(self.cache, "builds", name)
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "wb") as handle:
            handle.write(b"z" * size)
        old = NOW - 9 * HOUR
        for root, dirs, files in os.walk(target):
            for entry in dirs + files:
                os.utime(os.path.join(root, entry), (old, old))
            os.utime(root, (old, old))
        return target

    def manual(self, ops, *, scan_rows=(), entries=(), images=(), containers=(), **over):
        removed = []

        def make_remove(roots):
            def remove(path):
                removed.append(path)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)

            return remove

        out, err = io.StringIO(), io.StringIO()
        params = {
            "now": NOW,
            "out": out,
            "err": err,
            "max_paths": 25,
            "make_remove": make_remove,
            "remove_image": removed.append,
            "scan": lambda root: list(scan_rows),
            "list_images": lambda prefix: list(images),
            "list_containers": lambda: list(containers),
            "resolve_tags": lambda script, checkouts: set(),
            "entries": None if entries is None else list(entries),
            "live": set(),
            "list_worktrees": lambda root, setting: empty_listing(),
            "worktrees_setting": ".worktrees/",
            "state_path": self.stamp,
            "env": self.env,
        }
        params.update(over)
        code = drive.manual_reclaim([ops], **params)
        return code, out.getvalue(), err.getvalue(), removed

    def test_sweep_removes_done_ticket_dir_stamps_and_exits_zero(self):
        target = self.old_build_dir()
        code, out, err, removed = self.manual(
            self.write_ops(),
            scan_rows=[dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
        )
        self.assertEqual(code, drive.OK)
        self.assertEqual(removed, [target])
        self.assertFalse(os.path.exists(target))
        self.assertIn(target, out)
        self.assertEqual(err, "")
        self.assertEqual(drive.load_reclaim_stamp(self.stamp), NOW)

    def test_json_output_parses(self):
        target = self.old_build_dir()
        code, out, _err, _removed = self.manual(
            self.write_ops(),
            scan_rows=[dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            as_json=True,
        )
        self.assertEqual(code, drive.OK)
        doc = json.loads(out)
        self.assertTrue(doc["swept"])
        self.assertEqual(doc["removed"], [target])
        self.assertEqual(doc["kept"], [])
        self.assertIsInstance(doc["notes"], list)

    def test_disabled_max_paths_exits_1_without_a_stamp(self):
        target = self.old_build_dir()
        code, out, _err, removed = self.manual(
            self.write_ops(),
            scan_rows=[dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=[finished_entry("acme", 1102)],
            max_paths=0,
        )
        self.assertEqual(code, drive.NO)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertFalse(os.path.exists(self.stamp))

    def test_missing_entries_exits_1(self):
        target = self.old_build_dir()
        code, _out, _err, removed = self.manual(
            self.write_ops(),
            scan_rows=[dir_entry(target, mtime=NOW - 9 * HOUR)],
            entries=None,
        )
        self.assertEqual(code, drive.NO)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))

    def test_no_roots_exits_1(self):
        out, err = io.StringIO(), io.StringIO()
        code = drive.manual_reclaim(
            [],
            now=NOW,
            out=out,
            err=err,
            max_paths=25,
            make_remove=lambda roots: lambda path: None,
            remove_image=lambda image_id: None,
            scan=lambda root: [],
            list_images=lambda prefix: [],
            list_containers=lambda: [],
            resolve_tags=lambda script, checkouts: set(),
            entries=[],
            live=set(),
            list_worktrees=lambda root, setting: empty_listing(),
            worktrees_setting=".worktrees/",
            state_path=self.stamp,
            env=self.env,
        )
        self.assertEqual(code, drive.NO)
        self.assertFalse(os.path.exists(self.stamp))

    def test_stamp_write_failure_warns_and_still_exits_zero(self):
        target = self.old_build_dir()
        with mock.patch.object(drive, "save_reclaim_stamp", side_effect=OSError("read-only")):
            code, _out, err, removed = self.manual(
                self.write_ops(),
                scan_rows=[dir_entry(target, mtime=NOW - 9 * HOUR)],
                entries=[finished_entry("acme", 1102)],
            )
        self.assertEqual(code, drive.OK)
        self.assertEqual(removed, [target])
        self.assertIn("cannot write the reclaim stamp", err)

    def test_bad_rules_refuse_with_usage(self):
        code, out, _err, removed = self.manual(
            self.write_ops('[hygiene.x]\nrepo = "acme"\nkind = "dir"\n'),
            entries=[],
        )
        self.assertEqual(code, drive.USAGE)
        self.assertEqual(removed, [])
        self.assertIn("hygiene.x", out)


class ProductionRegistryEntriesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-registry-entries-")

    def test_missing_agents_dir_reads_as_none(self):
        missing = os.path.join(self.tmp.name, "no-agents")
        self.assertIsNone(drive.production_registry_entries(missing))

    def test_file_instead_of_agents_dir_reads_as_none(self):
        target = os.path.join(self.tmp.name, "agents")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        self.assertIsNone(drive.production_registry_entries(target))

    def test_empty_agents_dir_reads_as_empty(self):
        agents = os.path.join(self.tmp.name, "agents")
        os.makedirs(agents)
        self.assertEqual(drive.production_registry_entries(agents), [])

    def test_entry_file_is_returned(self):
        agents = os.path.join(self.tmp.name, "agents")
        os.makedirs(agents)
        with open(os.path.join(agents, "agent-acme-1102.json"), "w", encoding="utf-8") as handle:
            json.dump(finished_entry("acme", 1102), handle)
        self.assertEqual(drive.production_registry_entries(agents), [finished_entry("acme", 1102)])


class ReclaimPassTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-reclaim-pass-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.cache = os.path.join(self.tmp.name, "cache")
        self.state = os.path.join(self.tmp.name, "state")
        os.makedirs(self.cache)
        os.makedirs(self.state)
        self.env = {"KORAPY_CACHE": self.cache, "KORAPY_STATE": self.state}
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(self.ops)
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(OPS_TOML)

    def old_build_dir(self):
        target = os.path.join(self.cache, "builds", "build-1102-slug")
        os.makedirs(target)
        with open(os.path.join(target, "out.bin"), "wb") as handle:
            handle.write(b"z" * 128)
        old = NOW - 9 * HOUR
        for root, dirs, files in os.walk(target):
            for entry in dirs + files:
                os.utime(os.path.join(root, entry), (old, old))
            os.utime(root, (old, old))
        return target

    def run_pass(self, store, found, **fields):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env):
            code = hermetic_pass(store, self.lock, out, err, plan=False, found=found, **fields)
        return code, out.getvalue(), err.getvalue()

    def seams(self, target, entries):
        removed = []

        def make_remove(roots):
            def remove(path):
                removed.append(path)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)

            return remove

        return {
            "reclaim_make_remove": make_remove,
            "reclaim_remove_image": removed.append,
            "reclaim_scan": lambda root: [dir_entry(target, mtime=NOW - 9 * HOUR)],
            "reclaim_entries_fn": lambda: entries,
            "reclaim_live_fn": lambda: set(),
            "reclaim_list_worktrees": lambda root, setting: empty_listing(),
            "reclaim_worktrees_setting": ".worktrees/",
            "reclaim_state_path": os.path.join(self.state, "reclaim.json"),
            "reclaim_every_s": 3600,
            "reclaim_max_paths": 25,
            "removed": removed,
        }

    def test_periodic_sweep_reclaims_through_the_pass(self):
        target = self.old_build_dir()
        store = stored(self.db, [])
        self.addCleanup(store.close)
        project = project_named("proj", root=self.ops)
        fields = self.seams(target, [finished_entry("acme", 1102)])
        removed = fields.pop("removed")
        journal_path = os.path.join(self.state, "journal.jsonl")
        code, _out, err = self.run_pass(
            store, [project], journal_path=journal_path, now=NOW, **fields
        )
        self.assertEqual(removed, [target])
        self.assertFalse(os.path.exists(target))
        self.assertIn("reclaimed", err)
        self.assertIn(target, err)
        with open(journal_path, encoding="utf-8") as handle:
            body = handle.read()
        self.assertIn('"event": "reclaim"', body)
        self.assertIn(target, body)

    def test_pass_surfaces_reclaim_skip_notes(self):
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[hygiene.x]\nrepo = "acme"\nkind = "dir"\n')
        target = self.old_build_dir()
        store = stored(self.db, [])
        self.addCleanup(store.close)
        project = project_named("proj", root=self.ops)
        fields = self.seams(target, [])
        fields.pop("removed")
        journal_path = os.path.join(self.state, "journal.jsonl")
        code, _out, err = self.run_pass(
            store, [project], journal_path=journal_path, now=NOW, **fields
        )
        self.assertIn("reclaim skipped", err)
        self.assertTrue(os.path.exists(target))
        with open(journal_path, encoding="utf-8") as handle:
            body = handle.read()
        self.assertIn("reclaim skipped", body)

    def test_fresh_stamp_skips_the_sweep(self):
        target = self.old_build_dir()
        store = stored(self.db, [])
        self.addCleanup(store.close)
        project = project_named("proj", root=self.ops)
        fields = self.seams(target, [finished_entry("acme", 1102)])
        removed = fields.pop("removed")
        drive.save_reclaim_stamp(fields["reclaim_state_path"], now=NOW)
        calls = []
        fields["reclaim_entries_fn"] = lambda: calls.append("entries") or []
        fields["reclaim_live_fn"] = lambda: calls.append("live") or set()
        code, _out, err = self.run_pass(store, [project], now=NOW, **fields)
        self.assertEqual(removed, [])
        self.assertTrue(os.path.exists(target))
        self.assertNotIn("reclaimed", err)
        self.assertEqual(calls, [])

    def test_unwired_pass_sweeps_nothing(self):
        target = self.old_build_dir()
        store = stored(self.db, [])
        self.addCleanup(store.close)
        project = project_named("proj", root=self.ops)
        drive.save_reclaim_stamp(os.path.join(self.state, "reclaim.json"), now=0.0)
        code, _out, err = self.run_pass(store, [project], now=NOW)
        self.assertTrue(os.path.exists(target))
        self.assertNotIn("reclaimed", err)

    def test_pass_sweep_reclaims_images_through_the_threaded_seams(self):
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(IMAGE_OPS_TOML)
        image_id = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"
        removed_images = []
        store = stored(self.db, [])
        self.addCleanup(store.close)
        project = project_named("proj", root=self.ops)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env):
            hermetic_pass(
                store,
                self.lock,
                out,
                err,
                plan=False,
                found=[project],
                now=NOW,
                reclaim_make_remove=lambda roots: lambda path: None,
                reclaim_remove_image=removed_images.append,
                reclaim_scan=lambda root: [],
                reclaim_list_images=lambda prefix: [
                    hygiene.ImageEntry(
                        repository="acme-dev",
                        tag="aa00001",
                        id=image_id,
                        created=NOW - 8 * 24 * HOUR,
                        size=2_000_000_000,
                    )
                ],
                reclaim_list_containers=lambda: [],
                reclaim_resolve_tags=lambda script, checkouts: set(),
                reclaim_entries_fn=lambda: [],
                reclaim_live_fn=lambda: set(),
                reclaim_list_worktrees=lambda root, setting: empty_listing(),
                reclaim_worktrees_setting=".worktrees/",
                reclaim_state_path=os.path.join(self.state, "reclaim.json"),
                reclaim_every_s=3600,
                reclaim_max_paths=25,
            )
        self.assertEqual(removed_images, [image_id])


if __name__ == "__main__":
    unittest.main()
