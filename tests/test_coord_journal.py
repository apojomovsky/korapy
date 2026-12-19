"""Coordinator logbook and brief.

Offline: API tests use a temp state root and a fake clock; CLI tests
redirect the state dir through KORAPY_STATE; snapshot and PR
reads use injected fakes (never the real state dir, the network or the
board).
"""

import datetime
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from contextlib import redirect_stderr, redirect_stdout

from korapy import cli, coordcli
from korapy import coord

T0 = datetime.datetime(2026, 10, 14, tzinfo=datetime.timezone.utc)


def fake_snapshot():
    return {
        "attention": [{"kind": "question", "ref": "lib#1", "question": "merge?"}],
        "fleet": {"board_open": 2, "prs_open": 3, "units_active": 1},
    }


def snapshot_kwargs():
    """Canned production inputs for `snapshot.build`, with live fleet state."""
    from tests.test_snapshot import HOST, config, default_rows, quota_view, usage

    return {
        "now": 1_800_000_000.0,
        "host": HOST,
        "registry_view": default_rows(),
        "quota_view": quota_view(),
        "settings": config(),
        "usage_fn": usage,
        "tickets_view": [
            {
                "repo": "app",
                "number": 7,
                "title": "queued work",
                "project": "proj-a",
                "stage": "queued",
                "round": 0,
                "blocked_by": [],
                "pull": None,
                "since": None,
                "wait": None,
                "board_status": None,
                "board_matches": True,
            },
            {
                "repo": "app",
                "number": 8,
                "title": "under review",
                "project": "proj-a",
                "stage": "in review",
                "round": 1,
                "blocked_by": [],
                "pull": 101,
                "since": None,
                "wait": None,
                "board_status": None,
                "board_matches": True,
            },
            {
                "repo": "app",
                "number": 9,
                "title": "done",
                "project": "proj-a",
                "stage": "merged",
                "round": 1,
                "blocked_by": [],
                "pull": 99,
                "since": None,
                "wait": None,
                "board_status": None,
                "board_matches": True,
            },
        ],
        "events_view": [
            {"id": "e1", "kind": "question", "ref": "app#7", "question": "ship it?"},
            {"id": "e2", "kind": "held-merge", "ref": "app#8", "reason": "checks green"},
            {"id": "e3", "kind": "research", "ref": "app#9", "findings": "found it"},
        ],
    }


def real_snapshot_doc():
    """A real snapshot document from the production builder over canned views.

    No hand-made `fleet` key: the brief must derive its counts from the
    tickets rows and the fleet header, so this document reads zero counts
    on the old pass-through code.
    """
    from korapy import snapshot

    return snapshot.build(**snapshot_kwargs())


def fake_prs():
    return [
        {
            "repo": "lib",
            "number": 7,
            "title": "held one",
            "url": "http://x/7",
            "labels": [{"name": "needs-decision"}],
            "body": "",
        },
        {
            "repo": "hal",
            "number": 8,
            "title": "waits on a person",
            "url": "http://x/8",
            "labels": ["needs-human"],
            "body": "a plain body",
        },
        {
            "repo": "lib",
            "number": 9,
            "title": "plain",
            "url": "http://x/9",
            "labels": [],
            "body": "all green",
        },
    ]


class JournalApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def test_append_and_read_back(self):
        entry = coord.append_entry(
            "decision",
            "closed as covered",
            refs=["lib#1"],
            holder="h",
            generation=7,
            root=self.root,
            now=T0,
        )
        self.assertEqual(set(entry), {"at", "holder", "generation", "kind", "refs", "text"})
        self.assertEqual(entry["kind"], "decision")
        self.assertEqual(entry["refs"], ["lib#1"])
        live = coord.read_entries(root=self.root)
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["text"], "closed as covered")

    def test_all_kinds_accepted_bad_kind_rejected(self):
        for kind in coord.KINDS:
            coord.append_entry(kind, "t", root=self.root, now=T0)
        self.assertEqual(len(coord.read_entries(root=self.root)), len(coord.KINDS))
        with self.assertRaises(coord.UsageError):
            coord.append_entry("bogus", "t", root=self.root, now=T0)

    def test_followup_open_then_done_disappears(self):
        opened = coord.followup_add("check CI", holder="h", generation=1, root=self.root, now=T0)
        self.assertEqual(len(opened["id"]), 8)
        int(opened["id"], 16)
        live = coord.read_entries(root=self.root)
        self.assertEqual([e["id"] for e in coord.open_followups(live)], [opened["id"]])
        done = coord.followup_done(opened["id"], holder="h", generation=1, root=self.root, now=T0)
        self.assertEqual(done["id"], opened["id"])
        self.assertEqual(done["kind"], "done")
        live = coord.read_entries(root=self.root)
        self.assertEqual(coord.open_followups(live), [])

    def test_rotation_at_501_keeps_500_plus_archive_and_open(self):
        kept = coord.followup_add("keep me", holder="h", generation=1, root=self.root, now=T0)
        for i in range(500):
            coord.append_entry("note", f"n{i}", holder="h", generation=1, root=self.root, now=T0)
        live = coord.read_entries(root=self.root)
        self.assertEqual(len(live), 500)
        self.assertIn(kept["id"], coord.open_followup_ids(live))
        names = os.listdir(os.path.join(self.root, "coord"))
        archives = [n for n in names if n.startswith("journal-")]
        self.assertEqual(archives, ["journal-2026-10-14.jsonl"])

    def test_archives_older_than_14_days_removed(self):
        old = os.path.join(self.root, "coord", "journal-2026-09-01.jsonl")
        os.makedirs(os.path.dirname(old), exist_ok=True)
        with open(old, "w", encoding="utf-8") as handle:
            handle.write("{}\n")
        coord.append_entry("note", "t", holder="h", generation=1, root=self.root, now=T0)
        self.assertFalse(os.path.exists(old))

    def test_archive_names_lists_only_dated_archives_sorted(self):
        directory = os.path.join(self.root, "coord")
        os.makedirs(directory, exist_ok=True)
        for name in (
            "journal-2026-10-02.jsonl",
            "journal-2026-10-01.jsonl",
            "journal-draft.jsonl",
            "journal-.jsonl",
            "notes.jsonl",
        ):
            with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
                handle.write("{}\n")
        self.assertEqual(
            coord.journal_archive_names(directory),
            ["journal-2026-10-01.jsonl", "journal-2026-10-02.jsonl"],
        )

    def test_archive_names_missing_directory_is_empty(self):
        self.assertEqual(coord.journal_archive_names(os.path.join(self.root, "coord")), [])

    def test_brief_json_has_every_key(self):
        coord.append_entry(
            "handoff", "in flight: X", holder="h", generation=1, root=self.root, now=T0
        )
        coord.followup_add("open thing", holder="h", generation=1, root=self.root, now=T0)
        doc = real_snapshot_doc()
        self.assertNotIn("fleet", doc)
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        self.assertEqual(
            set(data),
            {
                "lease",
                "handoff",
                "followups",
                "entries",
                "attention",
                "fleet",
                "human_prs",
                "events",
                "rules_path",
            },
        )
        self.assertEqual(data["handoff"]["text"], "in flight: X")
        self.assertEqual(len(data["followups"]), 1)
        self.assertEqual(data["fleet"], {"board_open": 2, "prs_open": 1, "units_active": 1})
        self.assertEqual({item["ref"] for item in data["attention"]}, {"app#7", "app#8", "app#9"})
        self.assertEqual([p["number"] for p in data["human_prs"]], [7, 8])
        self.assertEqual(data["rules_path"], coord.RULES_PATH)
        text = coord.render_brief_text(data)
        for section in (
            "lease:",
            "handoff",
            "follow-ups:",
            "entries (last",
            "events:",
            "fleet:",
            "maintainer PRs:",
            "rules:",
        ):
            self.assertIn(section, text)
        self.assertLess(text.index("lease:"), text.index("handoff"))
        self.assertLess(text.index("handoff"), text.index("follow-ups:"))
        self.assertLess(text.index("follow-ups:"), text.index("entries (last"))
        self.assertLess(text.index("entries (last"), text.index("events:"))
        self.assertLess(text.index("events:"), text.index("fleet:"))
        self.assertLess(text.index("fleet:"), text.index("maintainer PRs:"))
        self.assertLess(text.index("maintainer PRs:"), text.index("rules:"))

    def test_brief_writes_no_journal(self):
        data = coord.brief(root=self.root, now=T0, snapshot_fn=fake_snapshot, prs_fn=fake_prs)
        self.assertEqual(data["entries"], [])
        self.assertFalse(os.path.exists(os.path.join(self.root, "coord", "journal.jsonl")))

    def test_brief_entries_n_zero_and_negative(self):
        coord.append_entry("note", "a", root=self.root, now=T0)
        coord.append_entry("note", "b", root=self.root, now=T0)
        for count, want in ((0, []), (-1, [])):
            self.assertEqual(
                coord.brief(
                    root=self.root,
                    now=T0,
                    snapshot_fn=fake_snapshot,
                    prs_fn=fake_prs,
                    entries_n=count,
                )["entries"],
                want,
            )
        self.assertEqual(
            len(
                coord.brief(
                    root=self.root, now=T0, snapshot_fn=fake_snapshot, prs_fn=fake_prs, entries_n=1
                )["entries"]
            ),
            1,
        )

    def test_stale_generation_refused(self):
        with self.assertRaises(coord.StaleLeaseError):
            coord.require_current(99, root=self.root)


class JournalCliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"KORAPY_STATE": tmp.name, "KORAPY_PROJECT": "demo"})
        env.start()
        self.addCleanup(env.stop)
        for name, fake in (("_coord_snapshot", fake_snapshot), ("_coord_human_prs", fake_prs)):
            patcher = mock.patch.object(coordcli, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = cli.main(list(argv))
            except SystemExit as exit_:
                code = exit_.code
        return code, out.getvalue(), err.getvalue()

    def test_log_followup_handoff_brief(self):
        code, out, _ = self._run(["coord", "log", "decision", "did X", "--ref", "lib#1"])
        self.assertEqual(code, 0)
        self.assertIn("logged decision", out)
        code, out, _ = self._run(["coord", "followup", "add", "check CI"])
        self.assertEqual(code, 0)
        fid = out.strip().split()[-1]
        self.assertEqual(len(fid), 8)
        code, out, _ = self._run(["coord", "followup", "list"])
        self.assertEqual(code, 0)
        self.assertIn(fid, out)
        code, out, _ = self._run(["coord", "followup", "done", fid])
        self.assertEqual(code, 0)
        code, out, _ = self._run(["coord", "followup", "list"])
        self.assertEqual(code, 0)
        self.assertNotIn(fid, out)
        code, out, _ = self._run(["coord", "handoff", "in flight: X"])
        self.assertEqual(code, 0)
        code, out, _ = self._run(["coord", "brief"])
        self.assertEqual(code, 0)
        self.assertIn("in flight: X", out)

    def test_stale_generation_refused_without_blocking_manual(self):
        self._run(["coord", "acquire", "--holder", "cli-one"])
        code, _, err = self._run(["coord", "log", "note", "x", "--coord-generation", "99"])
        self.assertEqual(code, cli.RACE)
        self.assertIn("generation 1 is current", err)
        code, out, _ = self._run(["coord", "log", "note", "x", "--coord-generation", "1"])
        self.assertEqual(code, 0)
        self.assertIn("logged note", out)


class BriefFromRealSnapshotTest(unittest.TestCase):
    """The brief derives fleet counts from the real snapshot document."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def test_fleet_counts_come_from_the_snapshot_document(self):
        doc = real_snapshot_doc()
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        self.assertEqual(data["fleet"], {"board_open": 2, "prs_open": 1, "units_active": 1})

    def test_attention_items_come_from_the_snapshot_panel(self):
        doc = real_snapshot_doc()
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        by_ref = {item["ref"]: item for item in data["attention"]}
        self.assertEqual(by_ref["app#7"]["kind"], "question")
        self.assertIn("ship it?", by_ref["app#7"]["question"])
        self.assertEqual(by_ref["app#8"]["kind"], "held-merge")
        self.assertEqual(by_ref["app#9"]["kind"], "research")
        self.assertIn("found it", by_ref["app#9"]["findings"])

    def test_brief_flattens_stale_merge_refusals(self):
        panel = {
            "state": "ready",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
            "merge_refusals": [
                {
                    "ref": "acme/app#9",
                    "reason": "tests+checks",
                    "age_s": 3700.0,
                    "count": 8,
                },
            ],
        }
        (item,) = coord.attention_from_snapshot({"attention": panel})
        self.assertEqual(item["kind"], "merge-refused")
        self.assertEqual(item["ref"], "acme/app#9")
        text = coord.render_brief_text(
            {
                "lease": {},
                "handoff": None,
                "followups": [],
                "entries": [],
                "attention": [item],
                "events": [],
                "fleet": {},
            }
        )
        self.assertIn("! merge-refused acme/app#9: tests+checks", text)

    def test_brief_flattens_gave_up_ships(self):
        panel = {
            "state": "ready",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
            "ship_gave_up": [
                {
                    "ref": "fix/2330-ship",
                    "ticket": 2330,
                    "branch": "fix/2330-ship",
                    "failed_tests": ["tests.test_m.C.test_b"],
                    "log": "/tmp/ship.log",
                    "age_s": 400.0,
                    "count": 2,
                    "retry_due": False,
                },
            ],
        }
        (item,) = coord.attention_from_snapshot({"attention": panel})
        self.assertEqual(item["kind"], "ship-gave-up")
        self.assertEqual(item["ref"], "fix/2330-ship")
        text = coord.render_brief_text(
            {
                "lease": {},
                "handoff": None,
                "followups": [],
                "entries": [],
                "attention": [item],
                "events": [],
                "fleet": {},
            }
        )
        self.assertIn("! ship-gave-up fix/2330-ship: tests.test_m.C.test_b", text)

    def test_brief_skips_unknown_or_missing_give_ups(self):
        for gave_up in ("unknown", ValueError("torn"), None):
            with self.subTest(gave_up=gave_up):
                panel = {
                    "state": "ready",
                    "needs_decision": [],
                    "ready_to_merge": [],
                    "research": [],
                    "ship_gave_up": gave_up,
                }
                self.assertEqual(coord.attention_from_snapshot({"attention": panel}), [])
        panel = {
            "state": "ready",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
        }
        self.assertEqual(coord.attention_from_snapshot({"attention": panel}), [])

    def test_brief_skips_unknown_or_missing_refusals(self):
        for refusals in ("unknown", ValueError("torn"), None):
            with self.subTest(refusals=refusals):
                panel = {
                    "state": "ready",
                    "needs_decision": [],
                    "ready_to_merge": [],
                    "research": [],
                    "merge_refusals": refusals,
                }
                self.assertEqual(coord.attention_from_snapshot({"attention": panel}), [])
        panel = {
            "state": "ready",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
        }
        self.assertEqual(coord.attention_from_snapshot({"attention": panel}), [])

    def test_malformed_refusal_rows_fail_closed(self):
        panel = {
            "state": "ready",
            "needs_decision": [],
            "ready_to_merge": [],
            "research": [],
            "merge_refusals": ["acme/app#9"],
        }
        self.assertIsNone(coord.attention_from_snapshot({"attention": panel}))

    def test_text_renders_real_counts(self):
        doc = real_snapshot_doc()
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        self.assertIn(
            "fleet: board_open=2 prs_open=1 units_active=1",
            coord.render_brief_text(data),
        )

    def test_missing_keys_read_unknown_never_zero(self):
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: {}, prs_fn=None)
        self.assertEqual(
            data["fleet"],
            {"board_open": None, "prs_open": None, "units_active": None},
        )
        self.assertIsNone(data["attention"])
        self.assertIsNone(data["human_prs"])
        text = coord.render_brief_text(data)
        self.assertIn("board_open=unknown", text)
        self.assertIn("prs_open=unknown", text)
        self.assertIn("units_active=unknown", text)
        self.assertIn("attention: unknown", text)
        self.assertIn("maintainer PRs: unknown", text)

    def test_wrong_shaped_snapshot_fails_closed(self):
        with self.assertRaises(coord.SnapshotError):
            coord.brief(root=self.root, now=T0, snapshot_fn=lambda: [], prs_fn=fake_prs)

    def test_wrong_shaped_prs_fail_closed(self):
        with self.assertRaises(coord.SnapshotError):
            coord.brief(
                root=self.root,
                now=T0,
                snapshot_fn=real_snapshot_doc,
                prs_fn=lambda: {},
            )

    def test_terminal_stages_agree_with_tickets(self):
        from korapy import tickets as tickets_mod

        self.assertTrue(set(tickets_mod.TERMINAL_STAGES) <= set(tickets_mod.STAGES))
        self.assertIn("merged", tickets_mod.TERMINAL_STAGES)
        doc = real_snapshot_doc()
        merged_rows = [row for row in doc["tickets"] if row["stage"] == "merged"]
        self.assertTrue(merged_rows)
        fleet = coord.fleet_from_snapshot(doc)
        open_rows = [row for row in doc["tickets"] if row["stage"] != "merged"]
        self.assertEqual(fleet["board_open"], len(open_rows))

    def test_bad_ticket_row_reads_unknown(self):
        base = real_snapshot_doc()
        cases = []
        bad_stage = dict(base["tickets"][0])
        bad_stage["stage"] = 7
        cases.append(bad_stage)
        unknown_stage = dict(base["tickets"][0])
        unknown_stage["stage"] = "dropped"
        cases.append(unknown_stage)
        bad_pull = dict(base["tickets"][1])
        bad_pull["pull"] = "101"
        cases.append(bad_pull)
        bool_pull = dict(base["tickets"][1])
        bool_pull["pull"] = True
        cases.append(bool_pull)
        for bad_row in cases:
            with self.subTest(stage=bad_row.get("stage"), pull=bad_row.get("pull")):
                doc = dict(base)
                doc["tickets"] = [bad_row] + base["tickets"][1:]
                data = coord.brief(
                    root=self.root, now=T0, snapshot_fn=lambda doc=doc: doc, prs_fn=fake_prs
                )
                self.assertEqual(
                    data["fleet"],
                    {"board_open": None, "prs_open": None, "units_active": 1},
                )
                self.assertIn("board_open=unknown", coord.render_brief_text(data))

    def test_non_mapping_fleet_header_reads_units_unknown(self):
        base = real_snapshot_doc()
        for header in ("bogus", ["live"], 7):
            with self.subTest(header=header):
                doc = dict(base)
                doc["fleet_header"] = header
                data = coord.brief(
                    root=self.root, now=T0, snapshot_fn=lambda doc=doc: doc, prs_fn=fake_prs
                )
                self.assertEqual(
                    data["fleet"],
                    {"board_open": 2, "prs_open": 1, "units_active": None},
                )
                self.assertIn("units_active=unknown", coord.render_brief_text(data))

    def test_non_int_agents_live_reads_units_unknown(self):
        base = real_snapshot_doc()
        for live in (True, "1", 1.5, None):
            with self.subTest(agents_live=live):
                doc = dict(base)
                doc["fleet_header"] = dict(base["fleet_header"], agents_live=live)
                data = coord.brief(
                    root=self.root, now=T0, snapshot_fn=lambda doc=doc: doc, prs_fn=fake_prs
                )
                self.assertEqual(
                    data["fleet"],
                    {"board_open": 2, "prs_open": 1, "units_active": None},
                )
                self.assertIn("units_active=unknown", coord.render_brief_text(data))

    def test_negative_agents_live_reads_as_is(self):
        """`_is_int` accepts negatives, so -1 prints as a confident count."""
        base = real_snapshot_doc()
        doc = dict(base)
        doc["fleet_header"] = dict(base["fleet_header"], agents_live=-1)
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        self.assertEqual(data["fleet"]["units_active"], -1)
        self.assertIn("units_active=-1", coord.render_brief_text(data))

    def test_non_mapping_ticket_row_reads_fleet_unknown(self):
        base = real_snapshot_doc()
        doc = dict(base)
        doc["tickets"] = ["bogus"] + base["tickets"][1:]
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=fake_prs)
        self.assertEqual(
            data["fleet"],
            {"board_open": None, "prs_open": None, "units_active": 1},
        )
        self.assertIn("board_open=unknown", coord.render_brief_text(data))

    def test_non_mapping_attention_panel_reads_unknown(self):
        base = real_snapshot_doc()
        for panel in ("bogus", ["app#7"]):
            with self.subTest(panel=panel):
                doc = dict(base)
                doc["attention"] = panel
                data = coord.brief(
                    root=self.root, now=T0, snapshot_fn=lambda doc=doc: doc, prs_fn=fake_prs
                )
                self.assertIsNone(data["attention"])
                self.assertIn("attention: unknown", coord.render_brief_text(data))

    def test_non_mapping_snapshot_readers_fail_closed(self):
        for reader in (coord.fleet_from_snapshot, coord.attention_from_snapshot):
            with self.subTest(reader=reader.__name__):
                with self.assertRaises(coord.SnapshotError):
                    reader([])

    def test_unready_attention_panel_reads_unknown(self):
        base = real_snapshot_doc()
        panels = [
            {
                "state": "error",
                "error": "boom",
                "needs_decision": [],
                "ready_to_merge": [],
                "research": [],
            },
            {
                "state": "unknown",
                "needs_decision": "unknown",
                "ready_to_merge": "unknown",
                "research": "unknown",
            },
            {"state": "ready", "needs_decision": {}, "ready_to_merge": [], "research": []},
            {"state": "ready", "needs_decision": ["app#7"], "ready_to_merge": [], "research": []},
        ]
        for panel in panels:
            with self.subTest(state=panel.get("state")):
                doc = dict(base)
                doc["attention"] = panel
                data = coord.brief(
                    root=self.root, now=T0, snapshot_fn=lambda doc=doc: doc, prs_fn=fake_prs
                )
                self.assertIsNone(data["attention"])
                self.assertIn("attention: unknown", coord.render_brief_text(data))

    def test_non_mapping_pr_row_fails_closed(self):
        with self.assertRaises(coord.SnapshotError):
            coord.brief(
                root=self.root,
                now=T0,
                snapshot_fn=real_snapshot_doc,
                prs_fn=lambda: [{"repo": "lib", "labels": []}, "bad"],
            )

    def test_cli_snapshot_error_exits_usage(self):
        env = mock.patch.dict(os.environ, {"KORAPY_STATE": self.root, "KORAPY_PROJECT": "demo"})
        env.start()
        self.addCleanup(env.stop)
        with mock.patch.object(coordcli, "_coord_snapshot", lambda: []):
            with mock.patch.object(coordcli, "_coord_human_prs", fake_prs):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = cli.main(["coord", "brief"])
        self.assertEqual(code, 4)
        self.assertIn("not a mapping", err.getvalue())

    def test_cli_brief_shows_real_counts(self):
        env = mock.patch.dict(os.environ, {"KORAPY_STATE": self.root, "KORAPY_PROJECT": "demo"})
        env.start()
        self.addCleanup(env.stop)
        doc = real_snapshot_doc()
        for name, fake in (("_coord_snapshot", lambda: doc), ("_coord_human_prs", fake_prs)):
            patcher = mock.patch.object(coordcli, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["coord", "brief"])
        self.assertEqual(code, 0)
        self.assertIn("fleet: board_open=2 prs_open=1 units_active=1", out.getvalue())

    def test_coord_snapshot_reads_the_host_snapshot(self):
        from korapy import snapshot as snapshot_mod

        with mock.patch.object(snapshot_mod, "collect_kwargs", return_value=snapshot_kwargs()):
            doc = coordcli._coord_snapshot()
        self.assertNotIn("fleet", doc)
        self.assertIn("pipeline", doc)
        self.assertIn("fleet_header", doc)

    def test_coord_snapshot_failure_reads_unknown(self):
        from korapy import snapshot as snapshot_mod

        with mock.patch.object(snapshot_mod, "collect_kwargs", side_effect=OSError("gone")):
            doc = coordcli._coord_snapshot()
        data = coord.brief(root=self.root, now=T0, snapshot_fn=lambda: doc, prs_fn=None)
        self.assertIn("board_open=unknown", coord.render_brief_text(data))


if __name__ == "__main__":
    unittest.main()
