"""`korapy why REPO N` and `drive --plan --json`. Fakes only.

Every reader behind `why` is faked: the plan row, the claim, the
registry view, the session, the review record, the merge rows and
the journal. No tracker, no network, no subprocess, no real state
dir. The drive JSON plan runs the hermetic pass with plain-data
seams, like the other plan tests.
"""

import argparse
import io
import json
import os
import tempfile
import unittest

from korapy import admission, board, drive
from korapy import projects as projects_mod
from korapy import why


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


def fake_seams(doc, *, pairs=PAIRS):
    """Seams faking every reader behind one canned document."""
    store = object()
    registered = [project_named("proj-a")]
    setup = why.Setup(store=store, registered=registered, pairs=list(pairs))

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
    )


def run_why(doc, *argv, pairs=PAIRS):
    parser = argparse.ArgumentParser(prog="korapy")
    sub = parser.add_subparsers(dest="command", required=True)
    why.add_parser(sub, fake_seams(doc, pairs=pairs))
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


class DrivePlanJsonTest(unittest.TestCase):
    """`drive --plan --json` prints the candidate table as JSON."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-why-plan-")
        self.addCleanup(self.tmp.cleanup)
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


if __name__ == "__main__":
    unittest.main()
