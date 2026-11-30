"""Ticket 844: one pipeline stage per ticket in the snapshot.

Builder tests over plain data (board rows, claims, linked pulls,
review records, registry roles, drive waits): every stage transition,
two tickets sharing a number across repos, two agents on one ticket,
and the board-Status drift behind `board_matches`. Plus the snapshot
contract: `build` carries the section, and `GET /v1/snapshot` over the
fixture carries it with the documented types.

Offline: no `gh`, no systemd, no network beyond loopback, no real
state dirs (the contract test reads the committed fixture file only).
"""

import json
import unittest
from pathlib import Path

from korapy import board, reviewrecord, snapshot

T0 = 1_800_000_000.0
HOST = "host-1"
REPO = "owner/repo-a"
OTHER = "owner/repo-b"
DAY = 86_400.0


def item(
    repo=REPO,
    number=1,
    state="open",
    title="Do the thing",
    extra=None,
    fetched_at=T0,
    updated_at=T0,
    kind="issue",
):
    """One board store row as the tickets builder reads it."""
    return board.Item(
        repo=repo,
        number=number,
        kind=kind,
        title=title,
        body="",
        state=state,
        author="op",
        labels=[],
        priority="",
        assignees=[],
        url="",
        tracker_updated_at=updated_at,
        fetched_at=fetched_at,
        confidence=board.CONFIRMED,
        external=False,
        extra=dict(extra or {}),
        agent="",
        status="",
        from_fork=False,
    )


def pr(number=7, state="open", updated_at=T0, body="Closes #1"):
    """One stored pull-request row linking to ticket #1 of REPO."""
    return board.Item(
        repo=REPO,
        number=number,
        kind="pr",
        title="Change",
        body=body,
        state=state,
        author="op",
        labels=[],
        priority="",
        assignees=[],
        url="",
        tracker_updated_at=updated_at,
        fetched_at=T0,
        confidence=board.CONFIRMED,
        external=False,
        extra={},
        agent="",
        status="",
        from_fork=False,
    )


def record(verdict, findings=(), at=T0, reviewer="r1", author="a1"):
    """One review record as the builder reads it.

    Records always carry their reviewer and author, like
    `write_record` writes them; a record naming neither never
    approves, so bare fixtures would read as fixes wanted.
    """
    return {
        "verdict": verdict,
        "findings": list(findings),
        "at": at,
        "reviewer": reviewer,
        "author": author,
    }


def inputs(**overrides):
    """Default builder inputs: one open unclaimed ticket, no evidence."""
    params = {
        "now": T0,
        "issues": [item()],
        "pulls_by_ticket": {},
        "claims": {},
        "record_lists": {},
        "project_by_repo": {REPO: "proj-a", OTHER: "proj-b"},
        "waits": {},
    }
    params.update(overrides)
    return params


def decide(**overrides):
    """The row for ticket #1 of REPO in a section."""
    from korapy import tickets

    rows = tickets.build_section(**inputs(**overrides))
    first = [row for row in rows if row["repo"] == REPO and row["number"] == 1]
    assert len(first) == 1, rows
    return first[0]


class StageTransitions(unittest.TestCase):
    def test_queued_open_unclaimed(self):
        row = decide()
        self.assertEqual(row["stage"], "queued")
        self.assertEqual(row["round"], 0)
        self.assertIsNone(row["pull"])
        self.assertIsNone(row["wait"])
        self.assertTrue(row["board_matches"])

    def test_blocked_by_an_open_dependency(self):
        row = decide(
            issues=[item(extra={"blocked_by": [f"{REPO}#2"]}), item(number=2)],
        )
        self.assertEqual(row["stage"], "blocked")
        self.assertEqual(row["blocked_by"], [f"{REPO}#2"])

    def test_closed_dependency_unblocks(self):
        row = decide(
            issues=[
                item(extra={"blocked_by": [f"{REPO}#2"]}),
                item(number=2, state="closed", updated_at=T0),
            ],
        )
        self.assertEqual(row["stage"], "queued")

    def test_raw_blocked_by_string_blocks_verbatim(self):
        row = decide(issues=[item(extra={"blocked_by": "not a ref"})])
        self.assertEqual(row["stage"], "blocked")
        self.assertEqual(row["blocked_by"], ["not a ref"])

    def test_bare_number_resolves_against_the_ticket_repo(self):
        row = decide(
            issues=[item(extra={"blocked_by": ["#2"]}), item(number=2)],
        )
        self.assertEqual(row["stage"], "blocked")

    def test_bare_number_releases_on_a_closed_dependency(self):
        row = decide(
            issues=[
                item(extra={"blocked_by": ["#2"]}),
                item(number=2, state="closed", updated_at=T0),
            ],
        )
        self.assertEqual(row["stage"], "queued")

    def test_working_claim_without_pull(self):
        row = decide(
            claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
        )
        self.assertEqual(row["stage"], "working")
        self.assertEqual(row["round"], 1)
        self.assertEqual(row["since"], T0 - 60)

    def test_working_without_a_registry_row(self):
        row = decide(claims={(REPO, 1): {"agent": "gone", "claimed_at": T0 - 60}})
        self.assertEqual(row["stage"], "working")

    def test_in_review_open_pull_no_record(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
        )
        self.assertEqual(row["stage"], "in review")
        self.assertEqual(row["round"], 1)
        self.assertEqual(row["pull"], 7)
        self.assertEqual(row["since"], T0 - 30)

    def test_fixing_with_round_two(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
            record_lists={(REPO, 1): [record("block", [{"severity": "high"}], at=T0 - 20)]},
        )
        self.assertEqual(row["stage"], "fixing")
        self.assertEqual(row["round"], 2)
        self.assertEqual(row["since"], T0 - 20)

    def test_fixing_on_low_findings_is_shipping(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
            record_lists={(REPO, 1): [record("approve", [{"severity": "low"}], at=T0 - 20)]},
        )
        self.assertEqual(row["stage"], "shipping")
        self.assertEqual(row["round"], 1)

    def test_shipping_second_round_after_a_fix(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
            record_lists={
                (REPO, 1): [
                    record("block", [{"severity": "high"}], at=T0 - 40),
                    record("approve", [], at=T0 - 20),
                ]
            },
        )
        self.assertEqual(row["stage"], "shipping")
        self.assertEqual(row["round"], 2)

    def test_merged_closed_with_a_merged_pull(self):
        row = decide(
            issues=[item(state="closed")],
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "merged", "updated_at": T0 - 10}]},
        )
        self.assertEqual(row["stage"], "merged")
        self.assertEqual(row["pull"], 7)

    def test_merged_closed_as_done_without_a_pull(self):
        row = decide(issues=[item(state="closed")])
        self.assertEqual(row["stage"], "merged")

    def test_open_ticket_with_a_merged_pull_reads_merged(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "merged", "updated_at": T0 - 10}]},
        )
        self.assertEqual(row["stage"], "merged")

    def test_merged_pull_beats_an_open_blocker(self):
        row = decide(
            issues=[item(extra={"blocked_by": [f"{REPO}#2"]}), item(number=2)],
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "merged", "updated_at": T0 - 10}]},
        )
        self.assertEqual(row["stage"], "merged")

    def test_unproven_record_always_wants_a_fix(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
            record_lists={(REPO, 1): [record("approve", [], at=T0 - 20, reviewer="", author="")]},
        )
        self.assertEqual(row["stage"], "fixing")
        self.assertEqual(row["round"], 2)

    def test_merged_since_reads_the_newest_evidence(self):
        row = decide(
            issues=[item(state="closed", updated_at=T0 - 100)],
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "merged", "updated_at": T0 - 10}]},
        )
        self.assertEqual(row["stage"], "merged")
        self.assertEqual(row["since"], T0 - 10)

    def test_closed_pull_without_merge_is_no_pull_at_all(self):
        row = decide(
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "closed", "updated_at": T0 - 10}]},
        )
        self.assertEqual(row["stage"], "queued")
        self.assertIsNone(row["pull"])

    def test_blocked_beats_a_claim(self):
        row = decide(
            issues=[item(extra={"blocked_by": [f"{REPO}#2"]}), item(number=2)],
            claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
        )
        self.assertEqual(row["stage"], "blocked")


class BoardMatches(unittest.TestCase):
    def test_in_review_without_a_pull_is_working_and_differs(self):
        row = decide(
            issues=[item(extra={"board_status": "In review"})],
            claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
        )
        self.assertEqual(row["stage"], "working")
        self.assertFalse(row["board_matches"])
        self.assertEqual(row["board_status"], "In review")

    def test_in_review_without_a_pull_or_claim_is_queued_and_differs(self):
        row = decide(issues=[item(extra={"board_status": "In review"})])
        self.assertEqual(row["stage"], "queued")
        self.assertFalse(row["board_matches"])

    def test_in_review_with_an_open_pull_agrees(self):
        row = decide(
            issues=[item(extra={"board_status": "In review"})],
            pulls_by_ticket={(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0 - 30}]},
        )
        self.assertEqual(row["stage"], "in review")
        self.assertTrue(row["board_matches"])

    def test_done_without_evidence_differs(self):
        row = decide(issues=[item(extra={"board_status": "Done"})])
        self.assertFalse(row["board_matches"])

    def test_available_with_a_claim_differs(self):
        row = decide(
            issues=[item(extra={"board_status": "Todo"})],
            claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
        )
        self.assertFalse(row["board_matches"])

    def test_unrecognized_board_text_never_accuses(self):
        row = decide(issues=[item(extra={"board_status": "On fire"})])
        self.assertTrue(row["board_matches"])

    def test_substrings_never_accuse(self):
        for status in ("networking", "renewed", "Rework"):
            row = decide(issues=[item(extra={"board_status": status})])
            self.assertTrue(row["board_matches"], status)

    def test_whole_words_still_match(self):
        row = decide(
            issues=[item(extra={"board_status": "In Progress"})],
            claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
        )
        self.assertTrue(row["board_matches"])
        self.assertEqual(row["stage"], "working")


class SectionShape(unittest.TestCase):
    def test_same_number_in_two_repos_stays_two_rows(self):
        from korapy import tickets

        rows = tickets.build_section(**inputs(issues=[item(), item(repo=OTHER)]))
        self.assertEqual(
            [(row["repo"], row["number"]) for row in rows],
            [(REPO, 1), (OTHER, 1)],
        )

    def test_one_claim_is_one_row(self):
        from korapy import tickets

        rows = tickets.build_section(
            **inputs(
                claims={(REPO, 1): {"agent": "a1", "claimed_at": T0 - 60}},
            )
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage"], "working")

    def test_rows_sort_by_project_repo_number(self):
        from korapy import tickets

        rows = tickets.build_section(
            **inputs(
                issues=[item(repo=OTHER, number=9), item(number=2), item()],
                project_by_repo={REPO: "proj-b", OTHER: "proj-a"},
            )
        )
        self.assertEqual(
            [(row["project"], row["repo"], row["number"]) for row in rows],
            [("proj-a", OTHER, 9), ("proj-b", REPO, 1), ("proj-b", REPO, 2)],
        )

    def test_closed_long_ago_leaves_the_pipeline(self):
        from korapy import tickets

        rows = tickets.build_section(
            **inputs(issues=[item(), item(number=2, state="closed", updated_at=T0 - DAY)])
        )
        self.assertEqual([row["number"] for row in rows], [1])

    def test_closed_today_lists_as_merged(self):
        from korapy import tickets

        rows = tickets.build_section(
            **inputs(issues=[item(), item(number=2, state="closed", updated_at=T0 - 60)])
        )
        self.assertEqual(
            [(row["number"], row["stage"]) for row in rows], [(1, "queued"), (2, "merged")]
        )

    def test_row_keys_and_types(self):
        row = decide()
        self.assertEqual(
            sorted(row),
            [
                "blocked_by",
                "board_matches",
                "board_status",
                "number",
                "project",
                "pull",
                "repo",
                "round",
                "since",
                "stage",
                "title",
                "wait",
            ],
        )
        self.assertEqual(row["repo"], REPO)
        self.assertEqual(row["number"], 1)
        self.assertEqual(row["title"], "Do the thing")
        self.assertEqual(row["project"], "proj-a")

    def test_wait_comes_from_the_drive_section(self):
        row = decide(waits={(REPO, 1): "area `gpu` held by owner/repo-b#9"})
        self.assertEqual(row["wait"], "area `gpu` held by owner/repo-b#9")

    def test_stages_are_the_seven_words(self):
        from korapy import tickets

        self.assertEqual(
            tuple(tickets.STAGES),
            ("queued", "blocked", "working", "in review", "fixing", "shipping", "merged"),
        )


class LinkPulls(unittest.TestCase):
    def test_pr_rows_link_through_close_keywords(self):
        from korapy import tickets

        prs = [pr(body="Fixes #1\n\nSome text")]
        self.assertEqual(
            tickets.link_pulls(prs),
            {(REPO, 1): [{"number": 7, "state": "open", "updated_at": T0}]},
        )

    def test_closed_without_merge_links_nowhere(self):
        from korapy import tickets

        prs = [pr(state="closed", body="Closes #1")]
        self.assertEqual(tickets.link_pulls(prs), {})

    def test_other_repo_refs_do_not_attach(self):
        from korapy import tickets

        prs = [pr(body="Closes owner/repo-b#3")]
        self.assertEqual(tickets.link_pulls(prs), {})


class SnapshotContract(unittest.TestCase):
    def test_build_carries_the_section(self):
        from korapy import tickets

        rows = tickets.build_section(**inputs())
        doc = snapshot.build(
            T0,
            "host-1",
            [],
            {},
            {"admission.total_cap": 1, "admission.repo_cap": 1, "registry.count_toward_cap": True},
            lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            tickets_view=rows,
        )
        self.assertEqual(doc["schema_version"], 5)
        self.assertEqual(doc["tickets"], rows)

    def test_missing_tickets_view_errors_the_section(self):
        doc = snapshot.build(
            T0,
            "host-1",
            [],
            {},
            {"admission.total_cap": 1, "admission.repo_cap": 1, "registry.count_toward_cap": True},
            lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            tickets_view=None,
        )
        self.assertEqual(doc["tickets"], {"error": "tickets section not collected"})

    def test_broken_tickets_view_errors_the_section(self):
        doc = snapshot.build(
            T0,
            "host-1",
            [],
            {},
            {"admission.total_cap": 1, "admission.repo_cap": 1, "registry.count_toward_cap": True},
            lambda path: (0, 0, 0),
            drive_view={},
            resources_view={},
            tickets_view=ValueError("store gone"),
        )
        self.assertEqual(doc["tickets"], {"error": "store gone"})

    def test_tickets_is_an_error_section(self):
        self.assertIn("tickets", snapshot.ERROR_SECTIONS)


class ReviewRecordListing(unittest.TestCase):
    def test_all_records_lists_every_valid_record(self):
        import tempfile

        with tempfile.TemporaryDirectory() as sessions:
            reviewrecord.write_record(
                "repo-a",
                1,
                "c" * 40,
                reviewer="r1",
                verdict="block",
                author="a1",
                findings=[{"severity": "high"}],
                sessions_root=sessions,
                now=T0 - 40,
            )
            reviewrecord.write_record(
                "repo-a",
                1,
                "d" * 40,
                reviewer="r2",
                verdict="approve",
                author="a1",
                sessions_root=sessions,
                now=T0 - 20,
            )
            found = reviewrecord.all_records("repo-a", 1, sessions_root=sessions)
        self.assertEqual([entry["verdict"] for entry in found], ["block", "approve"])


class GatherWiring(unittest.TestCase):
    """`gather` joins the store, the records and the drive waits.

    The live path `collect_kwargs` runs: no `now` key (it passes its
    own), no git spawn, the store claim behind the stage, the short
    session dir behind the records, and the first project by name
    behind a repo two projects drive.
    """

    def setUp(self):
        import os
        import tempfile
        from unittest import mock

        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-tickets-"))
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env.update(
            KORAPY_STATE=os.path.join(self.tmp, "state"),
            KORAPY_SESSIONS=os.path.join(self.tmp, "sessions"),
            KORAPY_CONFIG=os.path.join(self.tmp, "config"),
            KORAPY_CACHE=os.path.join(self.tmp, "cache"),
        )
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))

    def write_host(self):
        import os

        from korapy import settings

        config = os.path.join(os.environ["KORAPY_CONFIG"], settings.HOST_CONFIG_NAME)
        os.makedirs(os.path.dirname(config), exist_ok=True)
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("[admission]\ntotal_cap = 4\n")

    def write_project(self, name, short):
        import os

        from korapy import projects, settings

        root = os.path.join(self.tmp, "roots", name)
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, settings.PROJECT_FILE), "w", encoding="utf-8") as handle:
            handle.write(
                f'[[repo]]\nname = "{short}"\ntracker.repo = "{REPO}"\ntracker.operators = ["op"]\n'
            )
        directory = projects.projects_dir()
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{name}.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'name = "{name}"\nunit_prefix = "{name}-"\nroot = "{root}"\nfloor = 0\n')

    def seed_store(self):
        from korapy import board

        with board.open_store() as store:
            store.upsert_item(item(extra={"board_status": "In review"}), operators=["op"], now=T0)
            store.upsert_item(pr(), operators=["op"], now=T0)
            store.claim(REPO, 1, "a1", HOST, now=T0 - 60)

    def test_gather_feeds_build_section(self):
        import os
        from unittest import mock

        from korapy import reviewrecord, tickets

        self.write_host()
        self.write_project("proj-a", "repo-a")
        self.write_project("proj-z", "repo-a")
        self.seed_store()
        reviewrecord.write_record(
            "repo-a",
            1,
            "c" * 40,
            reviewer="r1",
            verdict="block",
            author="a1",
            findings=[{"severity": "high"}],
            sessions_root=os.environ["KORAPY_SESSIONS"],
            now=T0 - 20,
        )
        drive_view = {"waits": [{"ticket": f"{REPO}#1", "code": "cap", "reason": "cap reached"}]}
        with mock.patch(
            "korapy.syncli._git", side_effect=AssertionError("gather must not shell git")
        ):
            found = tickets.gather(now=T0, drive_view=drive_view)
        self.assertNotIn("now", found)
        rows = tickets.build_section(now=T0, **found)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["stage"], "fixing")
        self.assertEqual(row["round"], 2)
        self.assertEqual(row["pull"], 7)
        self.assertEqual(row["project"], "proj-a")
        self.assertEqual(row["wait"], "cap reached")
        self.assertEqual(row["board_status"], "In review")
        self.assertTrue(row["board_matches"])

    def test_missing_store_reads_no_tickets(self):
        from korapy import tickets

        found = tickets.gather(now=T0, drive_view={})
        self.assertEqual(found, {"issues": []})
        self.assertEqual(tickets.build_section(now=T0, **found), [])


class FixtureContract(unittest.TestCase):
    @classmethod
    def fixture(cls):
        root = Path(__file__).resolve().parent.parent
        with open(root / "docs" / "assets" / "dashboard-fixture.json", encoding="utf-8") as handle:
            return json.load(handle)

    def test_fixture_tickets_cover_every_stage(self):
        from korapy import tickets

        doc = self.fixture()
        self.assertIn("tickets", doc)
        stages = {row["stage"] for row in doc["tickets"]}
        self.assertEqual(stages, set(tickets.STAGES))

    def test_fixture_rows_keep_the_documented_types(self):
        doc = self.fixture()
        self.assertIsInstance(doc["tickets"], list)
        self.assertTrue(doc["tickets"])
        for row in doc["tickets"]:
            self.assertIsInstance(row["repo"], str)
            self.assertIsInstance(row["number"], int)
            self.assertIsInstance(row["title"], str)
            self.assertTrue(row["project"] is None or isinstance(row["project"], str))
            self.assertIsInstance(row["round"], int)
            self.assertTrue(all(isinstance(ref, str) for ref in row["blocked_by"]))
            self.assertTrue(row["pull"] is None or isinstance(row["pull"], int))
            self.assertTrue(row["since"] is None or isinstance(row["since"], (int, float)))
            self.assertTrue(row["wait"] is None or isinstance(row["wait"], str))
            self.assertTrue(row["board_status"] is None or isinstance(row["board_status"], str))
            self.assertIsInstance(row["board_matches"], bool)

    def test_snapshot_route_serves_the_fixture_section(self):
        import http.client
        import threading

        from korapy import serve

        doc = self.fixture()
        server = serve.make_server(
            build=serve.fixture_build(
                str(
                    Path(__file__).resolve().parent.parent
                    / "docs"
                    / "assets"
                    / "dashboard-fixture.json"
                )
            ),
            quiet=True,
        )
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.daemon = True
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=10)
            try:
                conn.request("GET", "/v1/snapshot")
                resp = conn.getresponse()
                payload = json.loads(resp.read())
            finally:
                conn.close()
            self.assertEqual(resp.status, 200)
            self.assertEqual(payload["tickets"], doc["tickets"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)


if __name__ == "__main__":
    unittest.main()
