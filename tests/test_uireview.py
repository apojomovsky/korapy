"""Tests for the UI review step on `tui`-scoped tickets.

A ticket whose title scope is `(tui)` waits after its code review for
a UI review: the coordinator renders the TUI against a snapshot
carrying the case, then records the pass with
`korapy review ui-record` for the exact head. The record is one `.ok`
file per ticket and head; a head that is not the ticket's current
head is refused, and a ticket waiting on its review lists in snapshot
attention with the head it waits for. No test touches the network, a
real session dir or the host state: the forge is the in-memory
`FakeForge`, git clones and session/state dirs live in temp dirs.
"""

import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

HEAD_A = "a" * 40
HEAD_B = "b" * 40


class TitleScopeTest(unittest.TestCase):
    def test_tui_scope_requires_a_review(self):
        from korapy import uireview

        self.assertTrue(uireview.requires_ui_review("feat(tui): add the peek pane"))

    def test_tui_among_scopes_requires_a_review(self):
        from korapy import uireview

        self.assertTrue(uireview.requires_ui_review("fix(tui,docs): reword the hint"))

    def test_other_scope_needs_no_review(self):
        from korapy import uireview

        self.assertFalse(uireview.requires_ui_review("feat(api): add the peek route"))

    def test_bare_tui_without_parens_needs_no_review(self):
        from korapy import uireview

        self.assertFalse(uireview.requires_ui_review("feat tui: add the peek pane"))
        self.assertFalse(uireview.requires_ui_review("tui: add the peek pane"))

    def test_scope_match_is_case_insensitive(self):
        from korapy import uireview

        self.assertTrue(uireview.requires_ui_review("feat(TUI): add the peek pane"))

    def test_unusable_titles_need_no_review(self):
        from korapy import uireview

        for title in ("", None, 42, "feat(): empty scope"):
            self.assertFalse(uireview.requires_ui_review(title), repr(title))


class RecordFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = os.path.join(tmp.name, "state")
        env = mock.patch.dict(os.environ, {"KORAPY_STATE": self.state})
        env.start()
        self.addCleanup(env.stop)

    def test_write_then_read_round_trips(self):
        from korapy import uireview

        path = uireview.write_record("lib", 1, HEAD_A)
        self.assertTrue(path.endswith(".ok"))
        self.assertIn("lib-1", os.path.basename(path))
        self.assertIn(HEAD_A, os.path.basename(path))
        (record,) = uireview.load_all()
        self.assertEqual(record["repo"], "lib")
        self.assertEqual(record["number"], 1)
        self.assertEqual(record["head"], HEAD_A)

    def test_rerecording_the_same_head_is_a_no_op(self):
        from korapy import uireview

        first = uireview.write_record("lib", 1, HEAD_A)
        second = uireview.write_record("lib", 1, HEAD_A)
        self.assertEqual(first, second)
        self.assertEqual(len(uireview.load_all()), 1)

    def test_a_new_head_writes_a_new_file(self):
        from korapy import uireview

        uireview.write_record("lib", 1, HEAD_A)
        uireview.write_record("lib", 1, HEAD_B)
        self.assertEqual(len(uireview.load_all()), 2)

    def test_record_for_matches_the_exact_head(self):
        from korapy import uireview

        records = [
            {"repo": "lib", "number": 1, "head": HEAD_A},
            {"repo": "lib", "number": 1, "head": HEAD_B},
        ]
        self.assertIsNotNone(uireview.record_for(records, "lib", 1, HEAD_A))
        self.assertIsNone(uireview.record_for(records, "lib", 1, "c" * 40))
        self.assertIsNone(uireview.record_for(records, "lib", 2, HEAD_A))
        self.assertIsNone(uireview.record_for(records, "other", 1, HEAD_A))

    def test_unusable_heads_are_refused(self):
        from korapy import uireview

        for head in ("", "short", "z" * 40, None):
            with self.assertRaises(ValueError, msg=repr(head)):
                uireview.write_record("lib", 1, head)

    def test_no_records_reads_empty(self):
        from korapy import uireview

        self.assertEqual(uireview.load_all(), [])

    def test_a_torn_file_fails_closed(self):
        from korapy import uireview

        target = uireview.record_path("lib", 1, HEAD_A)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("not json\n")
        with self.assertRaises(ValueError):
            uireview.load_all()

    def test_a_wrong_shaped_record_fails_closed(self):
        from korapy import uireview

        target = uireview.record_path("lib", 1, HEAD_A)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"repo": "lib", "number": 1}) + "\n")
        with self.assertRaises(ValueError):
            uireview.load_all()

    def test_rerecord_keeps_the_first_write(self):
        from korapy import uireview

        first = uireview.write_record("lib", 1, HEAD_A, now=1.0)
        with open(first, encoding="utf-8") as handle:
            before = json.load(handle)
        second = uireview.write_record("lib", 1, HEAD_A, now=2.0)
        self.assertEqual(first, second)
        with open(first, encoding="utf-8") as handle:
            after = json.load(handle)
        self.assertEqual(after["at"], before["at"])
        self.assertEqual(after["at"], 1.0)

    def test_racing_write_keeps_the_first_write(self):
        from korapy import uireview

        first = uireview.write_record("lib", 1, HEAD_A, now=1.0)
        with mock.patch.object(uireview.os.path, "exists", return_value=False):
            second = uireview.write_record("lib", 1, HEAD_A, now=2.0)
        self.assertEqual(first, second)
        with open(first, encoding="utf-8") as handle:
            after = json.load(handle)
        self.assertEqual(after["at"], 1.0)


class ApprovingHeadsTest(unittest.TestCase):
    def record(self, commit, verdict="approve"):
        return {
            "repo": "lib",
            "number": 1,
            "commit": commit,
            "reviewer": "reviewer-1",
            "author": "author-1",
            "verdict": verdict,
            "findings": [],
        }

    def test_latest_approving_head_wins(self):
        from korapy import uireview

        lists = {("lib", 1): [self.record(HEAD_A), self.record(HEAD_B)]}
        self.assertEqual(uireview.approving_heads(lists), {("lib", 1): HEAD_B})

    def test_latest_block_leaves_no_approving_head(self):
        from korapy import uireview

        lists = {("lib", 1): [self.record(HEAD_A), self.record(HEAD_B, verdict="block")]}
        self.assertEqual(uireview.approving_heads(lists), {})

    def test_unusable_lists_read_no_head(self):
        from korapy import uireview

        self.assertEqual(uireview.approving_heads({}), {})
        self.assertEqual(uireview.approving_heads(None), {})
        self.assertEqual(uireview.approving_heads({("lib", 1): []}), {})


class WaitingRowsTest(unittest.TestCase):
    """A waiting ticket lists with the head it waits for.

    The passed review (an ok record for the latest approving head)
    lists nothing, a stale head (the ok record names an older head)
    lists the newer one, and a ticket outside the title scope never
    lists, whatever records it holds.
    """

    def test_passed_review_lists_nothing(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 1, "feat(tui): add the peek pane")],
            {("lib", 1): HEAD_A},
            [{"repo": "lib", "number": 1, "head": HEAD_A}],
            [("lib", "acme/lib")],
        )
        self.assertEqual(rows, [])

    def test_stale_head_lists_the_newer_one(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 1, "feat(tui): add the peek pane")],
            {("lib", 1): HEAD_B},
            [{"repo": "lib", "number": 1, "head": HEAD_A}],
            [("lib", "acme/lib")],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ref"], "acme/lib#1")
        self.assertEqual(rows[0]["head"], HEAD_B)

    def test_missing_record_lists_the_approving_head(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 1, "feat(tui): add the peek pane")],
            {("lib", 1): HEAD_A},
            [],
            [("lib", "acme/lib")],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["head"], HEAD_A)

    def test_outside_the_title_scope_never_lists(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 2, "feat(api): add the peek route")],
            {("lib", 2): HEAD_A},
            [],
            [("lib", "acme/lib")],
        )
        self.assertEqual(rows, [])

    def test_no_approving_review_lists_nothing(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 1, "feat(tui): add the peek pane")],
            {},
            [],
            [("lib", "acme/lib")],
        )
        self.assertEqual(rows, [])

    def test_malformed_rows_are_skipped(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [("acme/lib", 1, None), ("acme/lib", 0, "feat(tui): x"), "junk"],
            {("lib", 1): HEAD_A},
            [],
            [("lib", "acme/lib")],
        )
        self.assertEqual(rows, [])

    def test_rows_sort_by_ref(self):
        from korapy import uireview

        rows = uireview.waiting_rows(
            [
                ("acme/b", 2, "feat(tui): second"),
                ("acme/a", 1, "feat(tui): first"),
            ],
            {("b", 2): HEAD_A, ("a", 1): HEAD_B},
            [],
            [("a", "acme/a"), ("b", "acme/b")],
        )
        self.assertEqual([row["ref"] for row in rows], ["acme/a#1", "acme/b#2"])


class CollectWaitingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sessions = os.path.join(tmp.name, "sessions")
        self.state = os.path.join(tmp.name, "state")
        os.makedirs(self.sessions)
        env = mock.patch.dict(
            os.environ, {"KORAPY_SESSIONS": self.sessions, "KORAPY_STATE": self.state}
        )
        env.start()
        self.addCleanup(env.stop)

    def approve(self, repo, number, commit):
        from korapy import reviewrecord

        reviewrecord.write_record(
            repo,
            number,
            commit,
            reviewer="reviewer-1",
            author="author-1",
            verdict="approve",
            sessions_root=self.sessions,
        )

    def test_collect_joins_titles_approvals_and_records(self):
        from korapy import uireview

        self.approve("lib", 1, HEAD_A)
        tickets_view = [
            {"repo": "acme/lib", "number": 1, "title": "feat(tui): x", "stage": "shipping"}
        ]
        rows = uireview.collect_waiting(tickets_view, pairs=[("lib", "acme/lib")])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ref"], "acme/lib#1")
        self.assertEqual(rows[0]["head"], HEAD_A)

    def test_collect_without_tickets_fails_closed(self):
        from korapy import uireview

        with self.assertRaises(ValueError):
            uireview.collect_waiting(None, pairs=[("lib", "acme/lib")])

    def test_merged_row_never_waits(self):
        from korapy import uireview

        self.approve("lib", 1, HEAD_A)
        tickets_view = [
            {"repo": "acme/lib", "number": 1, "title": "feat(tui): x", "stage": "merged"}
        ]
        self.assertEqual(uireview.collect_waiting(tickets_view, pairs=[("lib", "acme/lib")]), [])


class UiRecordVerbTest(unittest.TestCase):
    def setUp(self):
        from tests.test_reviewrecord import git_in

        self.git_in = git_in
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "clone")
        self.sessions = os.path.join(tmp.name, "sessions")
        self.state = os.path.join(tmp.name, "state")
        os.makedirs(self.dir)
        self.git("init", "-q", "-b", "master")
        self.write("a.txt", "one\n")
        self.commit("init")
        self.head = self.rev("HEAD")
        from korapy import reviewrecord

        reviewrecord.write_record(
            "lib",
            1,
            self.head,
            reviewer="reviewer-1",
            author="author-1",
            verdict="approve",
            sessions_root=self.sessions,
        )
        env = mock.patch.dict(
            os.environ, {"KORAPY_SESSIONS": self.sessions, "KORAPY_STATE": self.state}
        )
        env.start()
        self.addCleanup(env.stop)
        here = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, here)

    def git(self, *cmd):
        return self.git_in(self.dir, *cmd)

    def rev(self, ref):
        return self.git("rev-parse", ref)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def args(self, **overrides):
        base = {
            "repo": "lib",
            "number": 1,
            "pr": 7,
            "head": self.head,
            "forge_repo": "acme/lib",
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    def record(self, args, fake):
        from korapy import reviewcli

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = reviewcli.cmd_ui_record(args, forge=fake)
        return code, out.getvalue(), err.getvalue()

    def forge(self, **overrides):
        from tests.test_forge import FakeForge, make_pr

        fields = {
            "repo": "acme/lib",
            "number": 7,
            "base_sha": "0" * 40,
            "head_sha": self.head,
        }
        fields.update(overrides)
        return FakeForge(pulls=[make_pr(**fields)])

    def record_path(self):
        from korapy import uireview

        return uireview.record_path("lib", 1, self.head, env={"KORAPY_STATE": self.state})

    def test_passed_review_records_the_head(self):
        code, out, _ = self.record(self.args(), self.forge())
        self.assertEqual(code, 0)
        self.assertIn(".ok", out)
        with open(self.record_path(), encoding="utf-8") as handle:
            payload = json.load(handle)
        self.assertEqual(payload["head"], self.head)

    def test_stale_head_is_refused(self):
        code, _, err = self.record(self.args(head=HEAD_B), self.forge())
        self.assertEqual(code, 1)
        self.assertIn("not the current head", err)
        self.assertFalse(os.path.exists(self.record_path()))

    def test_missing_code_review_is_refused(self):
        self.write("b.txt", "two\n")
        self.commit("more")
        other = self.rev("HEAD")
        code, _, err = self.record(self.args(head=other), self.forge(head_sha=other))
        self.assertEqual(code, 1)
        self.assertIn("no approving review record", err)

    def test_unreachable_forge_is_exit_3(self):
        from korapy import forge as forge_iface
        from korapy import reviewcli

        class Broken:
            def pull_request(self, repo, number):
                raise forge_iface.ForgeError("down")

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = reviewcli.cmd_ui_record(self.args(), forge=Broken())
        self.assertEqual(code, 3)

    def test_unresolvable_repo_is_usage(self):
        code, _, err = self.record(self.args(repo="bad repo!"), self.forge())
        self.assertEqual(code, 4)
        self.assertIn("review ui-record", err)

    def test_bad_forge_repo_is_usage(self):
        code, _, err = self.record(self.args(forge_repo="not-a-repo"), self.forge())
        self.assertEqual(code, 4)
        self.assertIn("owner/name", err)

    def test_unresolvable_head_is_usage(self):
        code, _, err = self.record(self.args(head="nope"), self.forge())
        self.assertEqual(code, 4)
        self.assertIn("does not resolve", err)

    def test_missing_origin_remote_is_exit_1(self):
        code, _, err = self.record(self.args(forge_repo=None), self.forge())
        self.assertEqual(code, 1)
        self.assertIn("no forge repo", err)


class AttentionWiringTest(unittest.TestCase):
    ROWS = [{"ref": "acme/lib#1", "head": HEAD_A, "title": "feat(tui): x"}]

    def test_waiting_rows_land_in_attention(self):
        from korapy import dashboard

        doc = dashboard.attention([], ui_reviews=list(self.ROWS))
        self.assertEqual(doc["ui_reviews"], self.ROWS)

    def test_unreadable_view_reads_unknown(self):
        from korapy import dashboard

        self.assertEqual(dashboard.attention([], ui_reviews=None)["ui_reviews"], "unknown")
        self.assertEqual(dashboard.attention([])["ui_reviews"], "unknown")
        self.assertEqual(
            dashboard.attention([], ui_reviews=ValueError("torn"))["ui_reviews"], "unknown"
        )
        self.assertEqual(dashboard.attention([], ui_reviews=["junk"])["ui_reviews"], "unknown")

    def test_snapshot_carries_the_waiting_rows(self):
        from korapy import snapshot

        doc = snapshot.build(
            now=0.0,
            host="host-1",
            registry_view=[],
            quota_view={},
            settings={},
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            uireview_view=list(self.ROWS),
        )
        self.assertEqual(doc["attention"]["ui_reviews"], self.ROWS)

    def test_snapshot_without_a_reading_marks_unknown(self):
        from korapy import snapshot

        doc = snapshot.build(
            now=0.0,
            host="host-1",
            registry_view=[],
            quota_view={},
            settings={},
            usage_fn=lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            uireview_view=ValueError("torn"),
        )
        self.assertEqual(doc["attention"]["ui_reviews"], "unknown")

    def test_brief_flattens_waiting_rows_as_ui_review(self):
        from korapy import coord

        snapshot_doc = {
            "attention": {
                "state": "ready",
                "needs_decision": [],
                "ready_to_merge": [],
                "research": [],
                "merge_refusals": [],
                "ship_gave_up": [],
                "ui_reviews": list(self.ROWS),
            }
        }
        items = coord.attention_from_snapshot(snapshot_doc)
        found = [item for item in items if item["kind"] == "ui-review"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["head"], HEAD_A)

    def test_brief_skips_a_missing_key(self):
        from korapy import coord

        snapshot_doc = {
            "attention": {
                "state": "ready",
                "needs_decision": [],
                "ready_to_merge": [],
                "research": [],
                "merge_refusals": [],
                "ship_gave_up": [],
            }
        }
        items = coord.attention_from_snapshot(snapshot_doc)
        self.assertEqual(items, [])

    def test_timeline_marks_tui_titles_required(self):
        from korapy import timeline

        params = {
            "resolve": lambda repo: ("lib", "acme/lib"),
            "store": lambda tracker_repo, number: {
                "issue": {"title": "feat(tui): x", "state": "open", "updated_at": 7.0},
                "pulls": [],
                "claim": None,
            },
            "journal": lambda tracker_repo, number: [],
            "registry": lambda short_repo, tracker_repo, number: [],
            "records": lambda short_repo, number: [],
            "tracker": lambda tracker_repo, number: None,
            "pulls": lambda tracker_repo, number, stored: None,
            "forge": lambda tracker_repo, number: None,
            "limits": lambda short_repo: {},
        }
        bundle = timeline.assemble_bundle("lib", 1, now=100.0, **params)
        self.assertTrue(bundle["ui_required"])
        doc = timeline.build_timeline(bundle, 100.0)
        keys = [step["key"] for step in doc["steps"]]
        self.assertIn("ui_review", keys)

    def test_timeline_leaves_other_titles_not_required(self):
        from korapy import timeline

        params = {
            "resolve": lambda repo: ("lib", "acme/lib"),
            "store": lambda tracker_repo, number: {
                "issue": {"title": "feat(api): x", "state": "open", "updated_at": 7.0},
                "pulls": [],
                "claim": None,
            },
            "journal": lambda tracker_repo, number: [],
            "registry": lambda short_repo, tracker_repo, number: [],
            "records": lambda short_repo, number: [],
            "tracker": lambda tracker_repo, number: None,
            "pulls": lambda tracker_repo, number, stored: None,
            "forge": lambda tracker_repo, number: None,
            "limits": lambda short_repo: {},
        }
        bundle = timeline.assemble_bundle("lib", 1, now=100.0, **params)
        self.assertFalse(bundle["ui_required"])
