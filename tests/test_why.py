"""`korapy why REPO N` and `drive --plan --json`. Fakes only.

Every reader behind `why` is faked: the plan row, the claim, the
registry view, the session, the review record, the merge rows and
the journal. No tracker, no network, no subprocess, no real state
dir. The drive JSON plan runs the hermetic pass with plain-data
seams, like the other plan tests.
"""

import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from korapy import admission, board, drive, drivehub, pressure, prompts, reviewrecord, settings
from korapy import projects as projects_mod
from korapy import why
from tests import support
from tests.test_drive_branch_green import FakeBranchForge
from tests.test_tracker import FakeTracker, reading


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


def project_named(name, root=None):
    return projects_mod.Project(
        name=name,
        unit_prefix=name + "-agent-",
        root=root or os.path.join(tempfile.gettempdir(), "korapy-why-ops", name),
        eligibility=None,
    )


def policy_source(wants):
    lines = [
        "def eligible(rows, *, now):",
        "    from korapy.eligibility import StartRequest",
        "    return [",
    ]
    for repo, number, kind in wants:
        lines.append(f"        StartRequest({repo!r}, {number!r}, {kind!r}),")
    lines.append("    ]")
    return "\n".join(lines) + "\n"


T0 = 1_800_000_000.0
PAIRS = [("app", "owner/app")]


def claimed_doc():
    return why.explain(
        "app",
        12,
        plan={"project": "proj-a", "verdict": "start", "kind": "start", "reason": "gates passed"},
        claim={"agent": "agent-1", "host": "host-1", "epoch": 3, "claimed_at": T0 - 90},
        agents=[
            {
                "id": "agent-1",
                "state": "live",
                "role": "worker",
                "note": "doing things",
                "last_seen": T0 - 10,
            }
        ],
        session={
            "path": "/sessions/app-12/worker-2",
            "role": "worker",
            "gen": 2,
            "mtime": T0 - 300,
        },
        review={"verdict": "approve", "reviewer": "reviewer-1", "commit": "abc123", "at": T0 - 60},
        merge={
            "pr": 7,
            "checks": [
                {"name": "lock", "status": "ok", "detail": "the lock is free"},
                {"name": "checks", "status": "fail", "detail": "2 checks failed"},
            ],
        },
        journal=[
            {"event": "start", "at": T0 - 90, "ticket": "owner/app#12"},
            {"event": "skip", "at": T0 - 10, "ticket": "owner/app#12", "reason": "area busy"},
        ],
        now=T0,
    )


def held_doc():
    return why.explain(
        "app",
        13,
        plan={
            "project": "proj-a",
            "verdict": "skip",
            "kind": "start",
            "reason": "held: label hold",
        },
        now=T0,
    )


def unknown_doc():
    return why.explain("app", 99, now=T0)


class ExplainTest(unittest.TestCase):
    def test_claimed_ticket_marks_known_and_ages(self):
        doc = claimed_doc()
        self.assertTrue(doc["known"])
        self.assertEqual(doc["claim"]["age_s"], 90)
        self.assertEqual(doc["agents"][0]["age_s"], 10)
        self.assertEqual(doc["session"]["age_s"], 300)

    def test_held_ticket_is_known_through_the_plan_row(self):
        doc = held_doc()
        self.assertTrue(doc["known"])
        self.assertEqual(doc["plan"]["verdict"], "skip")
        self.assertIsNone(doc["claim"])
        self.assertEqual(doc["agents"], [])
        self.assertIsNone(doc["session"])
        self.assertIsNone(doc["review"])
        self.assertIsNone(doc["merge"])
        self.assertEqual(doc["journal"], [])

    def test_unknown_ticket_is_not_known(self):
        doc = unknown_doc()
        self.assertFalse(doc["known"])
        self.assertIsNone(doc["plan"])


class RenderTextTest(unittest.TestCase):
    def test_claimed_text_joins_every_section(self):
        text = why.render_text(claimed_doc())
        self.assertIn("app#12", text.splitlines()[0])
        self.assertIn("plan: proj-a start (gates passed)", text)
        self.assertIn("claim: agent-1 on host-1, age 90s (epoch 3)", text)
        self.assertIn("agent-1 live worker: doing things (age 10s)", text)
        self.assertIn("session: /sessions/app-12/worker-2 (worker gen 2, age 300s)", text)
        self.assertIn("review: approve by reviewer-1 (commit abc123)", text)
        self.assertIn("merge: pr 7, 2 checks: 1 ok, 1 fail", text)
        self.assertIn("journal (last 2):", text)

    def test_held_text_names_the_skip_reason(self):
        text = why.render_text(held_doc())
        self.assertIn("plan: proj-a skip (held: label hold)", text)
        self.assertIn("claim: none", text)

    def test_unknown_text_says_unknown(self):
        text = why.render_text(unknown_doc())
        self.assertIn("unknown ticket", text)
        self.assertIn("plan: none", text)


class RenderJsonTest(unittest.TestCase):
    def test_json_round_trips_the_document(self):
        for doc in (claimed_doc(), held_doc(), unknown_doc()):
            self.assertEqual(json.loads(why.render_json(doc)), doc)

    def test_unknown_json_marks_not_known(self):
        self.assertFalse(json.loads(why.render_json(unknown_doc()))["known"])


def fake_seams(doc, *, pairs=PAIRS, paused=None, note=None, backfill=None):
    """Seams faking every reader behind one canned document."""
    store = object()
    registered = [project_named("proj-a")]
    setup = why.Setup(
        store=store, registered=registered, pairs=list(pairs), paused=paused, note=note
    )

    def setup_fn():
        return setup

    return why.Seams(
        setup=setup_fn,
        plan_row=lambda _setup, _trackers, _number: doc["plan"],
        claim=lambda _setup, _trackers, _number: (
            {key: doc["claim"][key] for key in ("agent", "host", "epoch", "claimed_at")}
            if doc["claim"] is not None
            else None
        ),
        agents=lambda _setup, _repo, _number, _trackers, _local: list(doc["agents"]),
        session=lambda _setup, _local, _number: doc["session"],
        review=lambda _setup, _local, _number: doc["review"],
        merge=lambda _setup, _repo, _number: doc["merge"],
        journal=lambda _setup, _trackers, _number, _last: list(doc["journal"])[:_last],
        now=lambda: T0,
        worker=lambda _setup, _repo, _number, _trackers, _local: doc.get("worker"),
        backfill=lambda _s, _t, _n, _p: backfill,
    )


def run_why(doc, *argv, pairs=PAIRS, paused=None, note=None, backfill=None):
    parser = argparse.ArgumentParser(prog="korapy")
    sub = parser.add_subparsers(dest="command", required=True)
    why.add_parser(sub, fake_seams(doc, pairs=pairs, paused=paused, note=note, backfill=backfill))
    args = parser.parse_args(list(argv))
    out, err = io.StringIO(), io.StringIO()
    import contextlib

    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = args.func(args)
    return code, out.getvalue(), err.getvalue()


class CmdWhyTest(unittest.TestCase):
    def test_claimed_text(self):
        code, out, _ = run_why(claimed_doc(), "why", "app", "12")
        self.assertEqual(code, 0)
        self.assertIn("plan: proj-a start (gates passed)", out)

    def test_claimed_json(self):
        code, out, _ = run_why(claimed_doc(), "why", "app", "12", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["claim"]["agent"], "agent-1")

    def test_held_text_and_json(self):
        code, out, _ = run_why(held_doc(), "why", "app", "13")
        self.assertEqual(code, 0)
        self.assertIn("plan: proj-a skip (held: label hold)", out)
        code, out, _ = run_why(held_doc(), "why", "app", "13", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["plan"]["verdict"], "skip")

    def test_unknown_text_and_json(self):
        code, out, _ = run_why(unknown_doc(), "why", "app", "99")
        self.assertEqual(code, 1)
        self.assertIn("unknown ticket", out)
        code, out, _ = run_why(unknown_doc(), "why", "app", "99", "--json")
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out)["known"])

    def test_bad_number_is_usage(self):
        code, _, _ = run_why(claimed_doc(), "why", "app", "0")
        self.assertEqual(code, 4)

    def test_unknown_repo_is_usage(self):
        code, _, _ = run_why(claimed_doc(), "why", "owner/none", "12", pairs=[])
        self.assertEqual(code, 4)

    def test_bad_last_is_usage(self):
        code, _, err = run_why(claimed_doc(), "why", "app", "12", "--last", "0")
        self.assertEqual(code, 4)
        self.assertIn("--last", err)

    def test_unknown_plain_repo_name_is_not_known(self):
        code, out, _ = run_why(unknown_doc(), "why", "other", "99", pairs=[])
        self.assertEqual(code, 1)
        self.assertIn("unknown ticket", out)

    def test_degraded_note_reaches_stderr(self):
        code, _, err = run_why(
            held_doc(), "why", "app", "13", note="cannot read live units, treating as released"
        )
        self.assertEqual(code, 0)
        self.assertIn("cannot read live units", err)

    def test_unavailable_merge_line_names_no_merge_read(self):
        self.assertIn("merge: unavailable", why.render_text(held_doc()))
        self.assertIn("merge: unavailable", why.render_text(unknown_doc()))


class DrivePlanJsonTest(unittest.TestCase):
    """`drive --plan --json` prints the candidate table as JSON."""

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-why-plan-")
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.policies = os.path.join(self.tmp.name, "policies")
        os.makedirs(self.policies)

    def hermetic_plan(self, store, found, **fields):
        path = os.path.join(self.policies, "blue.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(policy_source(found[0][1]))
        projects = [
            projects_mod.Project(
                name=found[0][0],
                unit_prefix=found[0][0] + "-agent-",
                root=os.path.join(tempfile.gettempdir(), "korapy-why-ops", found[0][0]),
                eligibility=path + ":eligible",
            )
        ]
        out, err = io.StringIO(), io.StringIO()
        code = drive.run_pass(
            plan=True,
            store=store,
            lock_path=self.lock,
            out=out,
            err=err,
            now=2000.0,
            projects_fn=lambda: projects,
            live=frozenset(),
            limits=admission.Limits(total=4),
            quotas={},
            ledger={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            present_agents=frozenset(),
            live_units=frozenset(),
            gone_s=3600.0,
            driven={projects[0].name: frozenset({"app"})},
            as_json=True,
            **fields,
        )
        return code, out.getvalue(), err.getvalue()

    def test_plan_json_lists_candidates(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, _ = self.hermetic_plan(store, [("blue", [("app", 7, "start")])])
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(doc["label"], "plan")
        self.assertEqual(len(doc["candidates"]), 1)
        row = doc["candidates"][0]
        self.assertEqual(
            (row["project"], row["repo"], row["number"], row["verdict"]),
            ("blue", "app", 7, "start"),
        )
        self.assertIn("reason", row)
        self.assertIn("pulls_calls", doc)

    def test_plan_json_names_a_foreign_held_worktree(self):
        store = stored(self.db, [("app", 7, "open")])
        self.addCleanup(store.close)
        code, out, _ = self.hermetic_plan(
            store,
            [("blue", [("app", 7, "start")])],
            held_worktrees={("app", 7): "foreign-u"},
        )
        self.assertEqual(code, 0)
        doc = json.loads(out)
        (row,) = doc["candidates"]
        self.assertEqual(row["verdict"], "skip")
        self.assertIn("foreign-u", row["reason"])


class ResolveTest(unittest.TestCase):
    def test_short_spelling_matches_every_tracker(self):
        pairs = [("app", "owner/app"), ("app", "owner/app-fork")]
        trackers, local = why.resolve("app", pairs)
        self.assertEqual(trackers, ["owner/app", "owner/app-fork"])
        self.assertEqual(local, "app")

    def test_tracker_spelling_resolves_through_local_repo(self):
        trackers, local = why.resolve("owner/app", PAIRS)
        self.assertEqual(trackers, ["owner/app"])
        self.assertEqual(local, "app")

    def test_unknown_plain_name_passes_through(self):
        trackers, local = why.resolve("other", [])
        self.assertEqual((trackers, local), (["other"], "other"))

    def test_unknown_tracker_spelling_is_usage(self):
        with self.assertRaises(ValueError):
            why.resolve("owner/none", [])

    def test_local_half_agrees_with_local_repo(self):
        cases = [
            ("app", PAIRS),
            ("owner/app", PAIRS),
            ("other", []),
            ("app", [("app", "owner/a"), ("app", "owner/b")]),
        ]
        for repo, pairs in cases:
            with self.subTest(repo=repo):
                _, local = why.resolve(repo, pairs)
                self.assertEqual(local, reviewrecord.local_repo(repo, list(pairs)))


class JournalReadTest(unittest.TestCase):
    def write(self, directory, name, lines):
        with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
            handle.write("".join(line + "\n" for line in lines))

    def test_archives_then_live_filtered_to_the_ticket(self):
        tmp = support.tmp_dir(self, "korapy-why-journal-")
        self.write(
            tmp.name,
            "journal-2026-01-01.jsonl",
            [
                json.dumps({"event": "start", "at": 1, "ticket": "owner/app#12"}),
                "not json",
                json.dumps({"event": "start", "at": 2, "ticket": "owner/other#1"}),
            ],
        )
        live = os.path.join(tmp.name, "journal.jsonl")
        self.write(
            tmp.name,
            "journal.jsonl",
            [
                json.dumps({"event": "skip", "at": 3, "ticket": "owner/app#12"}),
                json.dumps({"event": "skip", "at": 4, "ticket": "owner/app#13"}),
            ],
        )
        rows = why.read_ticket_journal(["owner/app"], 12, 10, directory=tmp.name, live_path=live)
        self.assertEqual([row["at"] for row in rows], [1, 3])
        self.assertEqual(
            [
                row["at"]
                for row in why.read_ticket_journal(
                    ["owner/app"], 12, 1, directory=tmp.name, live_path=live
                )
            ],
            [3],
        )
        self.assertEqual(
            why.read_ticket_journal(["owner/missing"], 12, 10, directory=tmp.name, live_path=live),
            [],
        )

    def test_missing_journal_state_reads_empty(self):
        tmp = support.tmp_dir(self, "korapy-why-journal-")
        missing = os.path.join(tmp.name, "no-such-dir")
        rows = why.read_ticket_journal(
            ["owner/app"],
            12,
            10,
            directory=missing,
            live_path=os.path.join(missing, "journal.jsonl"),
        )
        self.assertEqual(rows, [])

    def test_unreadable_journal_file_fails_closed(self):
        tmp = support.tmp_dir(self, "korapy-why-journal-")
        with self.assertRaises(why.SetupError) as ctx:
            why.read_ticket_journal(["owner/app"], 12, 10, directory=tmp.name, live_path=tmp.name)
        self.assertIn("cannot read the journal file", str(ctx.exception))

    def test_unlistable_archive_dir_fails_closed(self):
        tmp = support.tmp_dir(self, "korapy-why-journal-")
        live = os.path.join(tmp.name, "journal.jsonl")
        self.write(tmp.name, "journal.jsonl", [])
        with self.assertRaises(why.SetupError) as ctx:
            why.read_ticket_journal(["owner/app"], 12, 10, directory=live, live_path=live)
        self.assertIn("cannot list the journal archives", str(ctx.exception))


class PausedTest(unittest.TestCase):
    def test_paused_line_does_not_mark_known(self):
        doc = why.explain("app", 99, paused="frozen for deploy", now=T0)
        self.assertFalse(doc["known"])
        self.assertEqual(doc["paused"], "frozen for deploy")
        self.assertIn("paused: frozen for deploy", why.render_text(doc))
        self.assertIn("unknown ticket", why.render_text(doc))
        self.assertEqual(json.loads(why.render_json(doc))["paused"], "frozen for deploy")

    def test_paused_claimed_ticket_reports_pause_first(self):
        code, out, _ = run_why(
            held_doc(), "why", "app", "13", pairs=PAIRS, paused="held by operator"
        )
        self.assertEqual(code, 0)
        headline, second, *_ = out.splitlines()
        self.assertEqual(headline, "app#13")
        self.assertEqual(second, "paused: held by operator")


class SetupErrorTest(unittest.TestCase):
    def test_reader_failure_is_usage_naming_the_cause(self):
        seams = fake_seams(claimed_doc())

        def boom(*_args):
            raise why.SetupError("the store is gone")

        seams = why.Seams(
            setup=seams.setup,
            plan_row=boom,
            claim=seams.claim,
            agents=seams.agents,
            session=seams.session,
            review=seams.review,
            merge=seams.merge,
            journal=seams.journal,
            now=seams.now,
        )
        parser = argparse.ArgumentParser(prog="korapy")
        sub = parser.add_subparsers(dest="command", required=True)
        why.add_parser(sub, seams)
        args = parser.parse_args(["why", "app", "12"])
        out, err = io.StringIO(), io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        self.assertEqual(code, 4)
        self.assertIn("the store is gone", err.getvalue())

    def test_plan_failure_reports_without_a_doubled_prefix(self):
        def fatal(_store, _out, err, **_kwargs):
            err.write("korapy drive: cannot read Status records: gone\n")
            return None, None, None, None, 0, None, "gone"

        setup = why.Setup(
            store=None,
            registered=[],
            pairs=[],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": [],
                "held_worktrees": {},
                "repo_map": {},
                "review_reader": None,
                "driven": set(),
            },
        )
        with mock.patch.object(drive, "plan_rows", fatal):
            with self.assertRaises(why.SetupError) as ctx:
                why._production_plan_row(setup, ["owner/app"], 12)
        self.assertEqual(str(ctx.exception), "cannot read Status records: gone")

    def test_production_plan_row_threads_load_inputs(self):
        seen = {}

        def planned(*_args, **kwargs):
            seen.update(kwargs)
            return (
                [
                    drive.Candidate(
                        project="blue",
                        repo="owner/app",
                        number=12,
                        kind="start",
                        verdict="skip",
                        reason="owner/app#12: host load 1.5 per cpu above max 1.2",
                    )
                ],
                [],
                0,
                False,
                0,
                None,
                None,
            )

        setup = why.Setup(
            store=None,
            registered=[],
            pairs=[],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": [],
                "held_worktrees": {},
                "repo_map": {},
                "review_reader": None,
                "driven": set(),
            },
            load_per_cpu=1.5,
            max_load_factor=2.0,
        )
        with mock.patch.object(drive, "plan_rows", planned):
            why._production_plan_row(setup, ["owner/app"], 12)
        self.assertEqual(seen.get("load_per_cpu"), 1.5)
        self.assertEqual(seen.get("max_load_factor"), 2.0)
        self.assertEqual(seen.get("unknown_passes"), 0)
        self.assertIsNone(seen.get("max_unknown_passes"))

    def test_production_setup_threads_load_inputs(self):
        store = mock.Mock()
        inputs = {"registered": [], "repo_map": {}}
        with (
            mock.patch.object(board, "open_store", return_value=store),
            mock.patch.object(drive, "production_plan_inputs", return_value=(inputs, None, None)),
            mock.patch.object(drive, "production_load_inputs", return_value=(1.5, 2.0, 3)),
            mock.patch.object(drive, "pause_reason", return_value=None),
            mock.patch.object(why, "_production_forge", return_value=None),
        ):
            setup = why._production_setup()
        self.assertEqual(setup.load_per_cpu, 1.5)
        self.assertEqual(setup.max_load_factor, 2.0)
        self.assertEqual(setup.unknown_passes, 0)
        self.assertEqual(setup.max_unknown_passes, 3)

    def test_production_setup_reads_host_settings_once(self):
        store = mock.Mock()
        inputs = {"registered": [], "repo_map": {}}
        resolved = {"admission.max_load_factor": 2.0}
        seen = {}

        def fake_forge(mapping):
            seen["forge"] = mapping
            return None

        def fake_load(mapping):
            seen["load"] = mapping
            return (None, 1.2, 3)

        with (
            mock.patch.object(board, "open_store", return_value=store),
            mock.patch.object(drive, "production_plan_inputs", return_value=(inputs, None, None)),
            mock.patch.object(why.settings, "load", return_value=resolved) as host_load,
            mock.patch.object(why, "_production_forge", side_effect=fake_forge),
            mock.patch.object(drive, "production_load_inputs", side_effect=fake_load),
            mock.patch.object(drive, "pause_reason", return_value=None),
        ):
            why._production_setup()
        self.assertEqual(host_load.call_count, 1)
        self.assertIs(seen.get("forge"), resolved)
        self.assertIs(seen.get("load"), resolved)

    def test_production_plan_row_threads_held_worktrees(self):
        seen = {}

        def planned(*_args, **kwargs):
            seen.update(kwargs)
            return (
                [
                    drive.Candidate(
                        project="blue",
                        repo="owner/app",
                        number=12,
                        kind="start",
                        verdict="skip",
                        reason="owner/app#12: claimed by a foreign launcher",
                    )
                ],
                [],
                0,
                False,
                0,
                None,
                None,
            )

        setup = why.Setup(
            store=None,
            registered=[],
            pairs=[],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": [],
                "held_worktrees": {("owner/app", 12): "foreign-u"},
                "repo_map": {},
                "review_reader": None,
                "driven": set(),
            },
        )
        with mock.patch.object(drive, "plan_rows", planned):
            found = why._production_plan_row(setup, ["owner/app"], 12)
        self.assertEqual(seen.get("held_worktrees"), {("owner/app", 12): "foreign-u"})
        self.assertIn("foreign launcher", found["reason"])


class ProductionPlanRowBranchGreenTest(unittest.TestCase):
    """`why` gates the ticket on the default-branch status, like `--plan`.

    The hermetic pass below reads the ops root and the board store from
    temporary directories with every host read faked, exactly like the
    `--plan` tests; the pulls seam is faked with no index and the only
    GitHub reader is the injected branch-green double, so a red
    default branch must refuse the startable ticket.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-why-branch-green-")
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.ops)
        self.store = stored(os.path.join(self.state, "board.sqlite"), [("acme/app", 7, "open")])
        self.addCleanup(self.store.close)
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n')
        policy = os.path.join(self.ops, "policy.py")
        with open(policy, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("acme/app", 7, "start")]))
        self.project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=self.ops,
            eligibility=policy + ":eligible",
        )
        env_patch = mock.patch.dict(
            os.environ, {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        units_patch = mock.patch("korapy.units.list_units", return_value=[])
        units_patch.start()
        self.addCleanup(units_patch.stop)

    def setup_with(self, forge):
        return why.Setup(
            store=self.store,
            registered=[self.project],
            pairs=[("app", "acme/app")],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": frozenset(),
                "held_worktrees": {},
                "repo_map": {"blue": {"app": "acme/app"}},
                "review_reader": None,
                "driven": {"blue": ["acme/app"]},
            },
            forge=forge,
        )

    def test_red_branch_names_the_branch_green_reason(self):
        forge = FakeBranchForge(red={"acme/app"})
        with mock.patch.object(drive, "production_pull_index", return_value=(None, None)):
            found = why._production_plan_row(self.setup_with(forge), ["acme/app"], 7)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["verdict"], "skip")
        self.assertIn("default branch is red", found["reason"])
        self.assertEqual(forge.calls, ["acme/app"])

    def test_green_branch_leaves_the_startable_ticket_alone(self):
        forge = FakeBranchForge(green={"acme/app"})
        with mock.patch.object(drive, "production_pull_index", return_value=(None, None)):
            found = why._production_plan_row(self.setup_with(forge), ["acme/app"], 7)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["verdict"], "start")
        self.assertEqual(forge.calls, ["acme/app"])


class ProductionPlanRowOpenPrTest(unittest.TestCase):
    """`why` refuses a fresh start on a ticket with an open linked pull.

    The hermetic pass below seeds one open ticket with no review
    record and threads a fake pulls index carrying one open pull, so
    the plan row must skip with the same open-pull reason the real
    pass prints. A pulls-index problem surfaces as a setup error,
    which `cmd_why` maps to exit 4 like `drive --plan`.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-why-open-pr-")
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.ops)
        self.store = stored(os.path.join(self.state, "board.sqlite"), [("acme/app", 7, "open")])
        self.addCleanup(self.store.close)
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n')
        policy = os.path.join(self.ops, "policy.py")
        with open(policy, "w", encoding="utf-8") as handle:
            handle.write(policy_source([("acme/app", 7, "start")]))
        self.project = projects_mod.Project(
            name="blue",
            unit_prefix="blue-agent-",
            root=self.ops,
            eligibility=policy + ":eligible",
        )
        env_patch = mock.patch.dict(
            os.environ, {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        units_patch = mock.patch("korapy.units.list_units", return_value=[])
        units_patch.start()
        self.addCleanup(units_patch.stop)

    def setup_with(self):
        return why.Setup(
            store=self.store,
            registered=[self.project],
            pairs=[("app", "acme/app")],
            inputs={
                "agent_states": {},
                "finished_for": {},
                "agent_roles": {},
                "agent_tickets": {},
                "live_units": frozenset(),
                "held_worktrees": {},
                "repo_map": {"blue": {"app": "acme/app"}},
                "review_reader": None,
                "driven": {"blue": ["acme/app"]},
                "resolved": {},
            },
            forge=None,
        )

    def test_open_pull_refuses_the_fresh_start(self):
        fake = FakeTracker([reading(repo="acme/app", number=7, updated_at=1900.0)])
        fake.index["acme/app"] = {7: [reading(repo="acme/app", number=9, kind="pr")]}
        index_for = drive.pulls_index_for(lambda repo: fake)
        with mock.patch.object(drive, "production_pull_index", return_value=(index_for, None)):
            found = why._production_plan_row(self.setup_with(), ["acme/app"], 7)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["verdict"], "skip")
        self.assertIn("pull #9 is open, not a fresh start", found["reason"])

    def test_a_released_finished_worker_reads_as_the_pass_routes_it(self):
        # The plan row judges the pull author by the same operators.
        # Only the kind is pinned: this store holds no pull row, so the
        # hold check on the pull's labels skips the routed review.
        for author, kind in (("alice", "review"), ("stranger", "start")):
            with self.subTest(author=author):
                fake = FakeTracker([reading(repo="acme/app", number=7, updated_at=1900.0)])
                fake.index["acme/app"] = {
                    7: [reading(repo="acme/app", number=9, kind="pr", author=author)]
                }
                setup = self.setup_with()
                assert isinstance(setup.inputs, dict)
                setup.inputs["finished_for"] = {("acme/app", 7): ("agent-7", "worker", "ok")}
                setup.inputs["operators"] = {"acme/app": ["alice"]}
                index_for = drive.pulls_index_for(lambda repo: fake)
                with mock.patch.object(
                    drive, "production_pull_index", return_value=(index_for, None)
                ):
                    found = why._production_plan_row(setup, ["acme/app"], 7)
                assert found is not None
                self.assertEqual(found["kind"], kind, found["reason"])

    def test_pull_index_problem_is_a_setup_error(self):
        with mock.patch.object(
            drive, "production_pull_index", return_value=(None, "test pulls problem")
        ):
            with self.assertRaises(why.SetupError) as ctx:
                why._production_plan_row(self.setup_with(), ["acme/app"], 7)
        self.assertIn("test pulls problem", str(ctx.exception))


class ProductionSetupForgeTest(unittest.TestCase):
    def test_production_setup_threads_the_pass_forge(self):
        store = mock.Mock()
        inputs = {"registered": [], "repo_map": {}}
        sentinel = object()
        with (
            mock.patch.object(board, "open_store", return_value=store),
            mock.patch.object(drive, "production_plan_inputs", return_value=(inputs, None, None)),
            mock.patch.object(drive, "production_load_inputs", return_value=(None, 1.2, 3)),
            mock.patch.object(drive, "pause_reason", return_value=None),
            mock.patch.object(why, "_production_forge", return_value=sentinel),
        ):
            setup = why._production_setup()
        self.assertIs(setup.forge, sentinel)

    def test_production_setup_forge_error_closes_store(self):
        store = mock.Mock()
        inputs = {"registered": [], "repo_map": {}}
        resolved = object()
        with (
            mock.patch.object(board, "open_store", return_value=store),
            mock.patch.object(drive, "production_plan_inputs", return_value=(inputs, None, None)),
            mock.patch.object(why.settings, "load", return_value=resolved),
            mock.patch.object(
                why,
                "_production_forge",
                side_effect=settings.SettingsError("bad host settings"),
            ) as forge,
        ):
            with self.assertRaises(why.SetupError):
                why._production_setup()
        store.close.assert_called_once_with()
        forge.assert_called_once_with(resolved)


class ProductionSessionTest(unittest.TestCase):
    def test_newest_leaf_wins_through_the_session_reader(self):
        tmp = support.tmp_dir(self, "korapy-why-session-")
        old = os.path.join(tmp.name, "worker-1")
        new = os.path.join(tmp.name, "worker-2")
        os.mkdir(old)
        os.mkdir(new)
        os.utime(old, (T0 - 300, T0 - 300))
        os.utime(new, (T0 - 60, T0 - 60))
        leaves = [
            prompts.Session(old, "worker", 1),
            prompts.Session(new, "worker", 2),
        ]
        setup = why.Setup(store=None, registered=[], pairs=[])
        with mock.patch.object(prompts, "ticket_sessions", lambda _repo, _number: leaves):
            self.assertEqual(
                why._production_session(setup, "app", 12),
                {"path": new, "role": "worker", "gen": 2, "mtime": T0 - 60},
            )

    def test_bad_ticket_spelling_reads_no_session(self):
        setup = why.Setup(store=None, registered=[], pairs=[])
        self.assertIsNone(why._production_session(setup, "", 0))


class ProductionReviewTest(unittest.TestCase):
    def test_nonplain_repo_reads_no_review(self):
        setup = why.Setup(store=None, registered=[], pairs=[])
        self.assertIsNone(why._production_review(setup, "a/b", 12))


class ProductionSetupPauseTest(unittest.TestCase):
    def test_hard_pause_file_feeds_the_setup_reading(self):
        store = mock.Mock()
        inputs = {"registered": [], "repo_map": {}}
        seen = {}

        def fake_reason(pause_path, freeze_path=None, hard_path=None):
            seen["hard_path"] = hard_path
            return "protect the budget"

        with (
            mock.patch.object(board, "open_store", return_value=store),
            mock.patch.object(drive, "production_plan_inputs", return_value=(inputs, None, None)),
            mock.patch.object(drive, "production_load_inputs", return_value=(None, 1.2, 3)),
            mock.patch.object(drive, "pause_reason", side_effect=fake_reason),
            mock.patch.object(why, "_production_forge", return_value=None),
        ):
            setup = why._production_setup()
        self.assertEqual(setup.paused, "protect the budget")
        self.assertEqual(seen["hard_path"], drive.hard_pause_path())


class DrivePlanJsonCmdTest(unittest.TestCase):
    """`cmd_drive` threads `--plan --json` through to the JSON plan. Fakes only.

    The store, host config, project registry and ops root are real
    files in temporary directories; the seeded row stands for
    tracker-synced state (the pulls seam is faked with no index, so
    the hermetic pass lists nothing). The systemd seam reads empty,
    the branch gate reads green, and the load gate reads quiet, so
    the hermetic pass starts the candidate.
    The JSON document stays on stdout while the sync-order line stays
    on stderr, so a future edit moving the note onto stdout (or
    dropping the `as_json` thread-through) fails here instead of
    passing the `run_pass`-level tests.
    """

    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-why-plan-cmd-")
        self.state = os.path.join(self.tmp.name, "state")
        self.config = os.path.join(self.tmp.name, "config")
        self.ops = os.path.join(self.tmp.name, "ops")
        os.makedirs(os.path.join(self.config, "projects.d"))
        os.makedirs(self.ops)
        store = stored(os.path.join(self.state, "board.sqlite"), [("acme/app", 7, "open")])
        store.close()
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n')
        with open(os.path.join(self.ops, "policy.py"), "w", encoding="utf-8") as handle:
            handle.write(policy_source([("acme/app", 7, "start")]))
        with open(
            os.path.join(self.config, "projects.d", "blue.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(
                "name = 'blue'\n"
                "unit_prefix = 'blue-agent-'\n"
                f"root = {self.ops!r}\n"
                "eligibility = 'policy.py:eligible'\n"
            )
        env_patch = mock.patch.dict(
            os.environ, {"KORAPY_STATE": self.state, "KORAPY_CONFIG": self.config}
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        units_patch = mock.patch("korapy.units.list_units", return_value=[])
        units_patch.start()
        self.addCleanup(units_patch.stop)
        all_patch = mock.patch("korapy.units.list_all", return_value=[])
        all_patch.start()
        self.addCleanup(all_patch.stop)
        branch_patch = mock.patch.object(
            drive,
            "branch_green_map",
            side_effect=lambda repos, forge=None, cache=None: (
                dict.fromkeys(repos, True),
                0,
            ),
        )
        branch_patch.start()
        self.addCleanup(branch_patch.stop)
        quiet = mock.patch(
            "korapy.pressure.production_read",
            return_value=pressure.Reading(load_per_cpu=0.1, mem_available_pct=80.0),
        )
        quiet.start()
        self.addCleanup(quiet.stop)

    def test_plan_json_through_cmd_drive(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(drive.sys, "stdout", out),
            mock.patch.object(drive.sys, "stderr", err),
            mock.patch.object(drive, "production_pull_index", return_value=(None, None)),
        ):
            code = drivehub.cmd_drive(argparse.Namespace(plan=True, json=True, drive_verb=None))
        self.assertEqual(code, 0)
        doc = json.loads(out.getvalue())
        self.assertEqual(doc["label"], "plan")
        self.assertEqual(len(doc["candidates"]), 1)
        row = doc["candidates"][0]
        self.assertEqual(
            (row["project"], row["repo"], row["number"], row["verdict"]),
            ("blue", "acme/app", 7, "start"),
        )
        self.assertIn("reason", row)
        self.assertIn("pulls_calls", doc)
        self.assertNotIn("candidates", err.getvalue())


def backfill_store(test, path, items):
    """A board store of open rows with labels, priority and body, closed with `test`."""
    store = board.open_store(os.path.join(path, "board.sqlite"))
    test.addCleanup(store.close)
    for repo, number, labels, priority, title, body in items:
        store.upsert_item(
            board.Item(
                repo=repo,
                number=number,
                kind="issue",
                title=title,
                body=body,
                state="open",
                author="operator",
                labels=list(labels),
                priority=priority,
                assignees=[],
                url=f"https://example.com/{repo}/{number}",
                tracker_updated_at=T0,
                fetched_at=T0,
                extra={},
            ),
            operators=["operator"],
            now=T0,
        )
    return store


def backfill_setup(store, root=None):
    """A why setup driving owner/app through one project at `root`."""
    name = "acme"
    return why.Setup(
        store=store,
        registered=[project_named(name, root=root)],
        pairs=[],
        inputs={"driven": {name: ["owner/app"]}},
        note=None,
    )


def host_backfill_on():
    """Host-layer settings with the backfill enabled, nested file shape."""
    return settings.resolve(host={"drive": {"backfill": {"enabled": True}}}, env={})


def host_backfill_off():
    """Host-layer settings with the backfill defaults (disabled)."""
    return settings.resolve(host={}, env={})


def ops_backfill_on():
    """Ops-layer settings with the backfill enabled: host stays off."""
    return settings.resolve(host={}, project={"drive": {"backfill": {"enabled": True}}}, env={})


@contextlib.contextmanager
def static_pass_context():
    """No live pass context: the production line falls back to static.

    Read-only `why` never touches live units or the journal on this
    path, so these tests record no external call.
    """
    with mock.patch.object(
        why.drive, "backfill_ticket_context", side_effect=ValueError("no pass context")
    ):
        yield


@contextlib.contextmanager
def isolated_host_config():
    """An empty host config, so resolver snapshot reads stay in the test.

    The one resolver reads the host and project tables from disk:
    point the host read at a temp dir so no test ever opens the real
    home config.
    """
    with tempfile.TemporaryDirectory(prefix="korapy-why-host-") as config_dir:
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env["KORAPY_CONFIG"] = config_dir
        with mock.patch.dict(os.environ, env, clear=True):
            yield


class BackfillLineTest(unittest.TestCase):
    def test_explain_carries_a_backfill_line(self):
        doc = why.explain("app", 13, plan=held_doc()["plan"], now=T0, backfill="held: x")
        self.assertEqual(doc["backfill"], "held: x")
        self.assertIn("backfill: held: x", why.render_text(doc))

    def test_backfill_alone_marks_the_ticket_known(self):
        doc = why.explain("app", 13, now=T0, backfill="held: x")
        self.assertTrue(doc["known"])
        self.assertEqual(json.loads(why.render_json(doc))["backfill"], "held: x")

    def test_cmd_why_prints_the_seam_line(self):
        doc = held_doc()
        seams = fake_seams(doc)
        import dataclasses

        seams = dataclasses.replace(
            seams, backfill=lambda _s, _t, _n, _p: "held: eligible for backfill, waiting for slot"
        )
        parser = argparse.ArgumentParser(prog="korapy")
        sub = parser.add_subparsers(dest="command", required=True)
        why.add_parser(sub, seams)
        args = parser.parse_args(["why", "app", "13"])
        out, err = io.StringIO(), io.StringIO()
        import contextlib

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = args.func(args)
        self.assertEqual(code, 0)
        self.assertIn("backfill: held: eligible for backfill, waiting for slot", out.getvalue())

    def test_production_line_for_a_held_low_ticket(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
            static_pass_context(),
        ):
            line = why._production_backfill(backfill_setup(store), ["owner/app"], 13, None)
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")

    def test_production_line_refuses_a_blocked_label(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low", "design"], "low", "Finding", "body 13")],
        )
        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
            static_pass_context(),
        ):
            line = why._production_backfill(backfill_setup(store), ["owner/app"], 13, None)
        self.assertIn("design", line)

    def test_production_line_folds_duplicates(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [
                ("owner/app", 13, ["hold", "priority:low"], "low", "Same", "same body"),
                ("owner/app", 14, ["priority:low"], "low", "Same", "same body"),
            ],
        )
        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
            static_pass_context(),
        ):
            line = why._production_backfill(backfill_setup(store), ["owner/app"], 13, None)
        self.assertIn("duplicate", line)

    def test_production_line_absent_for_unheld_tickets(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["priority:low"], "low", "Finding", "body 13")],
        )
        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
        ):
            line = why._production_backfill(backfill_setup(store), ["owner/app"], 13, None)
        self.assertIsNone(line)

    def test_production_line_absent_when_disabled(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_off()),
        ):
            line = why._production_backfill(backfill_setup(store), ["owner/app"], 13, None)
        self.assertIsNone(line)

    def test_production_line_reads_the_project_layer(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        ops = os.path.join(tmp.name, "ops")
        os.makedirs(ops)
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        seen = {}

        def fake_load(root):
            seen["root"] = root
            return host_backfill_on()

        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", fake_load),
            static_pass_context(),
        ):
            line = why._production_backfill(
                backfill_setup(store, root=ops), ["owner/app"], 13, None
            )
        self.assertEqual(seen, {"root": ops})
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")

    def test_production_line_reports_the_ops_setting(self):
        """The incident shape: only the ops layer enables the backfill.

        The fake answers the ops root alone and stays off otherwise,
        so a reader regressed to the host layer reports no line here.
        """
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        ops = os.path.join(tmp.name, "ops")
        os.makedirs(ops)
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )

        def fake_load(root):
            if root == ops:
                return ops_backfill_on()
            return host_backfill_off()

        with (
            isolated_host_config(),
            mock.patch.object(why.backfill, "load_settings", fake_load),
            static_pass_context(),
        ):
            line = why._production_backfill(
                backfill_setup(store, root=ops), ["owner/app"], 13, None
            )
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")

    def test_project_config_and_hold_label_share_one_read_per_file(self):
        """A save after the read cannot mix a new label with an old config."""
        tables = [
            {"drive": {"backfill": {"enabled": True}}, "board": {"hold_label": "parked"}},
            {"board": {"hold_label": "later"}},
        ]
        reads = []

        def racing(root):
            reads.append(root)
            return tables[min(len(reads), len(tables)) - 1]

        host_reads = []

        def host(env=None):
            host_reads.append(env)
            return {}

        setup = backfill_setup(None, root="/tmp/ops")
        with (
            isolated_host_config(),
            mock.patch.object(settings, "read_project", racing),
            mock.patch.object(settings, "read_host", host),
        ):
            config, label = why._project_backfill_config(setup, "owner/app")
        self.assertIsNotNone(config)
        self.assertTrue(config is not None and config.enabled)
        self.assertEqual(label, "parked")
        self.assertEqual(reads, ["/tmp/ops"])
        self.assertEqual(len(host_reads), 1)

    def test_project_config_survives_a_concurrent_settings_repair(self):
        """A resolver re-read racing a save reads as no line, never a traceback."""
        tmp = support.tmp_dir(self, "korapy-why-backfill-race-")
        ops = os.path.join(tmp.name, "ops")
        os.makedirs(ops)
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        setup = backfill_setup(store, root=ops)
        problems = (
            settings.SettingsError("korapy.toml: busy"),
            why.paths.PathError("KORAPY_CONFIG='relative' must be an absolute path"),
        )
        for problem in problems:
            with (
                self.subTest(problem=problem),
                mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
                mock.patch.object(why.backfill, "resolve_config", side_effect=problem),
            ):
                self.assertEqual(why._project_backfill_config(setup, "owner/app"), (None, None))

    def test_production_line_absent_for_an_undriven_repo(self):
        tmp = support.tmp_dir(self, "korapy-why-backfill-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        setup = why.Setup(store=store, registered=[], pairs=[], note=None)
        with mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()):
            line = why._production_backfill(setup, ["owner/app"], 13, None)
        self.assertIsNone(line)

    def test_backfill_line_marks_the_ticket_known(self):
        doc = why.explain("app", 13, plan=None, now=T0, backfill="held: x")
        self.assertTrue(doc["known"])
        self.assertEqual(json.loads(why.render_json(doc))["backfill"], "held: x")

    def test_cmd_why_exits_zero_for_a_held_ticket_with_a_backfill_line(self):
        code, out, _ = run_why(
            held_doc(),
            "why",
            "app",
            "13",
            backfill="held: eligible for backfill, waiting for slot",
        )
        self.assertEqual(code, 0)
        self.assertIn("backfill: held: eligible for backfill, waiting for slot", out)
        self.assertNotIn("unknown ticket", out)


class WorkerLineTest(unittest.TestCase):
    def failed_agents(self, outcome="failed", role="worker", state="finished", last_seen=None):
        return [
            {
                "id": "unit-1",
                "state": state,
                "role": role,
                "outcome": outcome,
                "note": "",
                "last_seen": T0 - 10 if last_seen is None else last_seen,
            }
        ]

    def section(self, **fields):
        values = {
            "agents": self.failed_agents(),
            "worker_resumes": {
                ("owner/app", 12): {"agent": "agent-1", "count": 1, "at": T0 - 100.0}
            },
            "spellings": ["app", "owner/app"],
            "number": 12,
            "holder": "agent-1",
            "resume_max": 3,
            "backoff_s": 600,
            "now": T0,
        }
        values.update(fields)
        return why.worker_section(**values)

    def test_a_failed_worker_counts_its_resumes_and_next_try(self):
        section = self.section()
        self.assertEqual(section, {"outcome": "failed", "resumed": 1, "of": 3, "next_in_s": 500.0})

    def test_a_timed_out_worker_counts_too(self):
        section = self.section(agents=self.failed_agents(outcome="timed-out"))
        self.assertEqual(section["outcome"], "timed-out")

    def test_an_ok_worker_shows_no_line(self):
        self.assertIsNone(self.section(agents=self.failed_agents(outcome="ok")))

    def test_a_finished_reviewer_shows_no_line(self):
        self.assertIsNone(self.section(agents=self.failed_agents(role="reviewer")))

    def test_a_live_worker_shows_no_line(self):
        self.assertIsNone(self.section(agents=self.failed_agents(state="live")))

    def test_a_resume_for_another_holder_reads_as_no_resume_yet(self):
        section = self.section(holder="agent-9")
        self.assertEqual(section, {"outcome": "failed", "resumed": 0, "of": 3, "next_in_s": None})

    def test_a_spent_budget_names_no_next_try(self):
        section = self.section(
            worker_resumes={("owner/app", 12): {"agent": "agent-1", "count": 3, "at": T0 - 100.0}}
        )
        self.assertEqual(section, {"outcome": "failed", "resumed": 3, "of": 3, "next_in_s": None})

    def test_newest_failed_run_wins(self):
        section = self.section(
            agents=self.failed_agents(outcome="ok")
            + self.failed_agents(outcome="failed", last_seen=T0 - 5),
        )
        self.assertEqual(section["outcome"], "failed")

    def test_explain_carries_the_worker_line(self):
        doc = why.explain(
            "app",
            12,
            claim={"agent": "agent-1", "host": "host-1", "epoch": 3, "claimed_at": T0 - 90},
            agents=self.failed_agents(),
            now=T0,
            worker={"outcome": "failed", "resumed": 1, "of": 3, "next_in_s": 500.0},
        )
        self.assertEqual(
            doc["worker"], {"outcome": "failed", "resumed": 1, "of": 3, "next_in_s": 500.0}
        )
        self.assertIn(
            "worker failed: failed, resumed 1 of 3, next try in 8 min", why.render_text(doc)
        )

    def test_exhausted_line_names_no_next_try(self):
        doc = why.explain(
            "app",
            12,
            now=T0,
            worker={"outcome": "failed", "resumed": 3, "of": 3, "next_in_s": None},
        )
        self.assertIn("worker failed: failed, resumed 3 of 3", why.render_text(doc))
        self.assertNotIn("next try", why.render_text(doc))

    def test_worker_alone_marks_nothing_known(self):
        doc = why.explain(
            "app",
            12,
            now=T0,
            worker={"outcome": "failed", "resumed": 0, "of": 3, "next_in_s": None},
        )
        self.assertFalse(doc["known"])

    def test_cmd_why_prints_the_worker_line(self):
        doc = dict(held_doc())
        doc["worker"] = {"outcome": "failed", "resumed": 1, "of": 3, "next_in_s": 500.0}
        code, out, _ = run_why(doc, "why", "app", "13")
        self.assertEqual(code, 0)
        self.assertIn("worker failed: failed, resumed 1 of 3, next try in 8 min", out)


class HostWorkerLimitsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = support.tmp_dir(self, "korapy-why-limits-")

    def limits(self, **env):
        with mock.patch.dict(os.environ, {"KORAPY_CONFIG": os.path.join(self.tmp.name, "missing")}):
            os.environ.pop("KORAPY_DRIVE_WORKER_RESUME_MAX", None)
            os.environ.pop("KORAPY_DRIVE_WORKER_RESUME_BACKOFF_S", None)
            os.environ.update(env)
            return why._host_worker_limits()

    def test_defaults_without_configuration(self):
        self.assertEqual(self.limits(), (3, 600))

    def test_custom_limits_resolve_like_the_pass(self):
        self.assertEqual(
            self.limits(
                KORAPY_DRIVE_WORKER_RESUME_MAX="5",
                KORAPY_DRIVE_WORKER_RESUME_BACKOFF_S="60",
            ),
            (5, 60),
        )

    def test_a_broken_value_falls_back_to_the_default(self):
        self.assertEqual(self.limits(KORAPY_DRIVE_WORKER_RESUME_MAX="bogus"), (3, 600))


def backfill_full_setup(store):
    return why.Setup(
        store=store,
        registered=[project_named("acme")],
        pairs=list(PAIRS),
        inputs={
            "repo_map": {"acme": {"app": "owner/app"}},
            "driven": {"acme": ["owner/app"]},
        },
        note=None,
    )


def backfill_context(*, free=3, used=0, branch_ok=None, claimed=None, prefix="", limits=None):
    if branch_ok is None:
        branch_ok = {"owner/app": True}
    if claimed is None:
        claimed = {"acme": set()}
    if limits is None:
        limits = (1, {})
    return ("acme", {"acme": free}, used, branch_ok, claimed, prefix, limits)


def backfill_patched(store, *, context, journal=()):
    full = backfill_full_setup(store)
    patches = [
        mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
        mock.patch.object(why.drive, "backfill_ticket_context", lambda **_kw: context),
        mock.patch("korapy.doctor.load_journal_tail", lambda *a, **k: list(journal)),
    ]
    return full, patches


class BackfillVerdictTest(unittest.TestCase):
    def verdict(
        self,
        labels=("hold", "priority:low"),
        free=3,
        used=0,
        branch_ok=None,
        journal=(),
        context=None,
        priority="low",
    ):
        tmp = support.tmp_dir(self, "korapy-why-verdict-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, list(labels), priority, "Finding", "body 13")],
        )
        if context is None:
            context = backfill_context(free=free, used=used, branch_ok=branch_ok)
        setup, patches = backfill_patched(store, context=context, journal=journal)
        for entered in patches:
            entered.start()
            self.addCleanup(entered.stop)
        return why._production_backfill(setup, ["owner/app"], 13, None)

    def test_eligible_line_reports_pass_context(self):
        self.assertEqual(self.verdict(), "held: eligible for backfill, waiting for slot")

    def test_bare_low_label_reads_eligible(self):
        self.assertEqual(
            self.verdict(labels=("hold", "bug", "low"), priority=""),
            "held: eligible for backfill, waiting for slot",
        )

    def test_full_slots_refuse_with_the_numbers(self):
        line = self.verdict(free=0)
        self.assertTrue(line.startswith("held: backfill not eligible: "), line)
        self.assertIn("has 0 free slots", line)
        self.assertIn("backfill needs 1", line)

    def test_daily_bound_refuses_with_used_and_cap(self):
        line = self.verdict(used=20)
        self.assertIn("daily bound exhausted (used 20 of 20)", line)

    def test_no_room_from_the_last_pass_names_the_room(self):
        journal = [
            {
                "event": "backfill-summary",
                "released": 0,
                "held": 4,
                "skipped": {"no-room": 4},
                "free": {"acme": 3},
                "proceeding": {"acme": 3},
                "release_room": {"acme": 0},
                "top": "no-room",
            }
        ]
        line = self.verdict(journal=journal)
        self.assertIn("no room", line)
        self.assertIn("3 proceeding rows", line)

    def test_legacy_summary_without_proceeding_reads_the_free_slots(self):
        journal = [
            {
                "event": "backfill-summary",
                "released": 0,
                "held": 4,
                "skipped": {"no-free-slot": 4},
                "free": {"acme": 3},
                "top": "no-free-slot",
            }
        ]
        line = self.verdict(journal=journal)
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")

    def test_red_branch_refuses_with_the_reading(self):
        line = self.verdict(branch_ok={"owner/app": False})
        self.assertIn("default branch is red", line)

    def test_an_unresolvable_context_falls_back_to_the_static_line(self):
        tmp = support.tmp_dir(self, "korapy-why-verdict-")
        store = backfill_store(
            self,
            tmp.name,
            [("owner/app", 13, ["hold", "priority:low"], "low", "Finding", "body 13")],
        )
        setup = backfill_full_setup(store)
        patches = [
            mock.patch.object(why.backfill, "load_settings", lambda root: host_backfill_on()),
            mock.patch.object(
                why.drive,
                "backfill_ticket_context",
                side_effect=Exception("registry down"),
            ),
        ]
        for entered in patches:
            entered.start()
            self.addCleanup(entered.stop)
        line = why._production_backfill(setup, ["owner/app"], 13, None)
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")


if __name__ == "__main__":
    unittest.main()
