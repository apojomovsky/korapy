"""T7 (#849): merged activity feed and shipped list.

Unit tests with two canned projects (merged order newest first,
project tags, `since` filtering, limit clamping, invalid parameters
answer 400) plus a contract test on a loopback server in fixture
mode. Offline: fakes at the production seams, no live GitHub, no
live host state.
"""

import copy
import json
import tempfile
import unittest

from korapy import projects, serve
from tests.test_serve import EVENT_ROWS, FakeBuilder, ServeCase, healthy_doc, journal_entry


def canned_projects():
    return [
        projects.Project(name="proj-a", unit_prefix="a-", root="/tmp/proj-a"),
        projects.Project(name="proj-b", unit_prefix="b-", root="/tmp/proj-b"),
    ]


def journal_at(text, at):
    row = journal_entry(0)
    row["at"] = at
    row["text"] = text
    return row


def resolved_event(eid, ref, resolved_at, first_seen="2026-01-01T00:00:00+00:00"):
    return {
        "id": eid,
        "kind": "held-merge",
        "ref": ref,
        "evidence": "e",
        "state": "s",
        "first_seen": first_seen,
        "resolved_at": resolved_at,
    }


class MergePure(unittest.TestCase):
    def test_merge_orders_newest_first_with_project_tags(self):
        merged = serve.merge_activity(
            {
                "proj-a": [journal_at("old-a", "2026-01-01T10:00:00+00:00")],
                "proj-b": [journal_at("new-b", "2026-01-01T12:00:00+00:00")],
            },
            {"proj-a": [resolved_event("e1", "app#9", "2026-01-01T11:00:00+00:00")]},
            None,
        )
        self.assertEqual(
            [row["text"] if row["source"] == "journal" else row["id"] for row in merged],
            ["new-b", "e1", "old-a"],
        )
        self.assertEqual([row["project"] for row in merged], ["proj-b", "proj-a", "proj-a"])
        self.assertEqual([row["source"] for row in merged], ["journal", "event", "journal"])

    def test_merge_skips_unresolved_events(self):
        merged = serve.merge_activity(
            {},
            {"proj-a": list(EVENT_ROWS)},
            None,
        )
        ids = [row["id"] for row in merged]
        self.assertNotIn("a1b2c3d4", ids)
        self.assertEqual(ids, ["c9d0e1f2", "e5f6a7b8"])

    def test_merge_since_filters_old_entries(self):
        import datetime

        since = datetime.datetime(2026, 1, 1, 11, 30, tzinfo=datetime.timezone.utc).timestamp()
        merged = serve.merge_activity(
            {
                "proj-a": [journal_at("old", "2026-01-01T10:00:00+00:00")],
                "proj-b": [journal_at("new", "2026-01-01T12:00:00+00:00")],
            },
            {},
            since,
        )
        self.assertEqual([row["text"] for row in merged], ["new"])

    def test_merge_keeps_unparseable_times(self):
        bad = journal_at("bad", "not-a-time")
        merged = serve.merge_activity({"proj-a": [bad]}, {}, 9999999999.0)
        self.assertEqual(len(merged), 1)

    def test_merge_since_boundary_is_inclusive(self):
        import datetime

        at = "2026-01-01T12:00:00+00:00"
        since = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
        merged = serve.merge_activity({"proj-a": [journal_at("edge", at)]}, {}, since)
        self.assertEqual([row["text"] for row in merged], ["edge"])

    def test_activity_limits_match_board_limits(self):
        self.assertEqual(serve.ACTIVITY_LIMIT_DEFAULT, serve.BOARD_LIMIT_DEFAULT)
        self.assertEqual(serve.ACTIVITY_LIMIT_MAX, serve.BOARD_LIMIT_MAX)


class ActivityRoute(ServeCase):
    def start_activity(self, journals, events, shipped=None, **kwargs):
        journals = copy.deepcopy(journals)
        events = copy.deepcopy(events)
        shipped = copy.deepcopy(shipped) if shipped is not None else []
        kwargs.setdefault("projects_fn", canned_projects)
        kwargs.setdefault("journal_fn", lambda project: list(journals.get(project, [])))
        kwargs.setdefault("events_fn", lambda project: list(events.get(project, [])))
        kwargs.setdefault("shipped_fn", lambda: list(shipped))
        server, _ = self.start_server(FakeBuilder(healthy_doc()), **kwargs)
        return server

    def get_json(self, server, target):
        status, headers, body = self.fetch(server, "GET", target)
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_merged_order_newest_first_with_project_tags(self):
        server = self.start_activity(
            {
                "proj-a": [journal_at("old-a", "2026-01-01T10:00:00+00:00")],
                "proj-b": [journal_at("new-b", "2026-01-01T12:00:00+00:00")],
            },
            {"proj-a": [resolved_event("e1", "app#9", "2026-01-01T11:00:00+00:00")]},
            shipped=[],
        )
        payload = self.get_json(server, "/v1/activity")
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["limit"], 100)
        self.assertIsNone(payload["since"])
        got = [(row["project"], row["source"]) for row in payload["entries"]]
        self.assertEqual(got, [("proj-b", "journal"), ("proj-a", "event"), ("proj-a", "journal")])

    def test_entry_key_sets(self):
        server = self.start_activity(
            {"proj-a": [journal_entry(0)]},
            {"proj-a": [resolved_event("e1", "app#9", "2026-01-02T00:00:00+00:00")]},
            shipped=[
                {"repo": "app", "number": 7, "title": "t", "merged_at": 1767225600.0, "rounds": 2}
            ],
        )
        payload = self.get_json(server, "/v1/activity")
        by_source = {row["source"]: row for row in payload["entries"]}
        self.assertEqual(
            set(by_source["journal"]),
            {"project", "source", "at", "holder", "generation", "kind", "refs", "text"},
        )
        self.assertEqual(
            set(by_source["event"]),
            {
                "project",
                "source",
                "at",
                "id",
                "kind",
                "ref",
                "evidence",
                "state",
                "first_seen",
                "resolved_at",
            },
        )
        self.assertEqual(by_source["event"]["at"], "2026-01-02T00:00:00+00:00")
        self.assertEqual(
            set(payload["shipped"][0]), {"repo", "number", "title", "merged_at", "rounds"}
        )

    def test_since_filtering(self):
        import datetime

        since = datetime.datetime(2026, 1, 1, 11, 30, tzinfo=datetime.timezone.utc).timestamp()
        server = self.start_activity(
            {
                "proj-a": [journal_at("old", "2026-01-01T10:00:00+00:00")],
                "proj-b": [journal_at("new", "2026-01-01T12:00:00+00:00")],
            },
            {},
        )
        payload = self.get_json(server, f"/v1/activity?since={since}")
        self.assertEqual(payload["since"], since)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["entries"][0]["text"], "new")

    def test_limit_defaults_and_clamps(self):
        journals = {
            "proj-a": [journal_at(f"e{n}", "2026-01-01T10:00:00+00:00") for n in range(250)]
        }
        server = self.start_activity(journals, {})
        payload = self.get_json(server, "/v1/activity")
        self.assertEqual(payload["limit"], 100)
        self.assertEqual(len(payload["entries"]), 100)
        self.assertEqual(payload["total"], 250)
        payload = self.get_json(server, "/v1/activity?limit=5000")
        self.assertEqual(payload["limit"], 1000)
        self.assertEqual(len(payload["entries"]), 250)

    def test_invalid_parameters_are_400_without_reading(self):
        seen = []
        server, _ = self.start_server(
            FakeBuilder(healthy_doc()),
            projects_fn=canned_projects,
            journal_fn=lambda project: (seen.append(project), [])[1],
            events_fn=lambda project: (seen.append(project), [])[1],
            shipped_fn=lambda: (seen.append("shipped"), [])[1],
        )
        for target in (
            "/v1/activity?since=many",
            "/v1/activity?since=",
            "/v1/activity?since=-1",
            "/v1/activity?since=nan",
            "/v1/activity?since=inf",
            "/v1/activity?limit=many",
            "/v1/activity?limit=-1",
            "/v1/activity?limit=",
        ):
            with self.subTest(target=target):
                status, _, body = self.fetch(server, "GET", target)
                self.assertEqual(status, 400, target)
                self.assertIn("error", json.loads(body))
        self.assertEqual(seen, [])

    def test_nameless_project_falls_back_to_str(self):
        sentinel = object()
        named = canned_projects()[0]
        listed = [sentinel, named]
        seen = []

        def journals(project):
            seen.append(project)
            return [journal_at(f"hello-{project}", "2026-01-01T10:00:00+00:00")]

        server, _ = self.start_server(
            FakeBuilder(healthy_doc()),
            projects_fn=lambda: list(listed),
            journal_fn=journals,
            events_fn=lambda project: [],
            shipped_fn=lambda: [],
        )
        payload = self.get_json(server, "/v1/activity")
        self.assertIs(listed[0], sentinel)
        self.assertEqual(seen, [str(sentinel), "proj-a"])
        self.assertEqual(payload["total"], 2)
        self.assertEqual([row["project"] for row in payload["entries"]], [str(sentinel), "proj-a"])

    def test_reader_failure_is_a_generic_500(self):
        def boom(project):
            raise OSError("gone")

        server, _ = self.start_server(
            FakeBuilder(healthy_doc()),
            projects_fn=canned_projects,
            journal_fn=boom,
        )
        status, _, body = self.fetch(server, "GET", "/v1/activity")
        self.assertEqual(status, 500)
        self.assertEqual(json.loads(body), {"error": "activity unavailable"})

    def test_shipped_sorts_newest_first_and_caps_to_limit(self):
        shipped = [
            {"repo": "app", "number": 1, "title": "old", "merged_at": 100.0, "rounds": 1},
            {"repo": "app", "number": 2, "title": "new", "merged_at": 300.0, "rounds": 3},
            {"repo": "app", "number": 3, "title": "mid", "merged_at": 200.0, "rounds": 2},
        ]
        server = self.start_activity({}, {}, shipped=shipped)
        payload = self.get_json(server, "/v1/activity?limit=2")
        self.assertEqual([row["number"] for row in payload["shipped"]], [2, 3])

    def test_production_shipped_reader_lists_closed_with_rounds(self):
        import os
        from unittest import mock

        from korapy import board, reviewrecord

        with tempfile.TemporaryDirectory(prefix="korapy-activity-shipped-") as tmp:
            state_dir = os.path.join(tmp, "state")
            sessions_dir = os.path.join(tmp, "sessions")
            os.makedirs(state_dir)
            os.makedirs(sessions_dir)
            with mock.patch.dict(
                os.environ, {"KORAPY_STATE": state_dir, "KORAPY_SESSIONS": sessions_dir}
            ):
                with board.open_store() as store:
                    store.upsert_item(
                        board.Item(
                            repo="app",
                            number=7,
                            title="seven",
                            state="open",
                            author="alice",
                            tracker_updated_at=100.0,
                        ),
                        operators=["alice"],
                        now=1000.0,
                    )
                    store.upsert_item(
                        board.Item(
                            repo="app",
                            number=9,
                            title="nine",
                            state="closed",
                            author="alice",
                            tracker_updated_at=300.0,
                        ),
                        operators=["alice"],
                        now=1000.0,
                    )
                    store.upsert_item(
                        board.Item(
                            repo="app",
                            number=8,
                            title="eight",
                            state="closed",
                            author="alice",
                            tracker_updated_at=200.0,
                        ),
                        operators=["alice"],
                        now=1000.0,
                    )
                reviews = reviewrecord.reviews_dir("app", 9, sessions_root=sessions_dir)
                os.makedirs(reviews, exist_ok=True)
                for name in ("review-aaa.json", "review-bbb.json"):
                    with open(os.path.join(reviews, name), "w", encoding="utf-8") as handle:
                        json.dump({"verdict": "approve", "reviewer": "r", "at": 1.0}, handle)
                rows = serve.read_shipped()
        self.assertEqual([(row["number"], row["rounds"]) for row in rows], [(9, 2), (8, 0)])
        self.assertEqual(rows[0]["merged_at"], 300.0)
        self.assertEqual(rows[0]["title"], "nine")


class CountReviewRounds(unittest.TestCase):
    def test_reads_through_public_all_records(self):
        from unittest import mock

        from korapy import reviewrecord

        with mock.patch.object(
            reviewrecord, "all_records", return_value=[{"a": 1}, {"b": 2}, {"c": 3}]
        ) as found:
            self.assertEqual(serve.count_review_rounds("app", 7), 3)
        found.assert_called_once_with("app", 7, None)

    def test_invalid_ticket_reads_zero(self):
        self.assertEqual(serve.count_review_rounds("not a repo!", 7), 0)
        self.assertEqual(serve.count_review_rounds("app", 0), 0)

    def test_unexpected_type_reads_zero(self):
        self.assertEqual(serve.count_review_rounds("app", 7, sessions_root=123), 0)

    def test_mistyped_rounds_read_zero_through_production_reader(self):
        import os
        from unittest import mock

        from korapy import board, reviewrecord

        with tempfile.TemporaryDirectory(prefix="korapy-activity-mistyped-") as tmp:
            state_dir = os.path.join(tmp, "state")
            sessions_dir = os.path.join(tmp, "sessions")
            os.makedirs(state_dir)
            os.makedirs(sessions_dir)
            with mock.patch.dict(
                os.environ, {"KORAPY_STATE": state_dir, "KORAPY_SESSIONS": sessions_dir}
            ):
                with board.open_store() as store:
                    store.upsert_item(
                        board.Item(
                            repo="app",
                            number=9,
                            title="nine",
                            state="closed",
                            author="alice",
                            tracker_updated_at=300.0,
                        ),
                        operators=["alice"],
                        now=1000.0,
                    )
                with mock.patch.object(reviewrecord, "all_records", side_effect=TypeError("boom")):
                    rows = serve.read_shipped()
        self.assertEqual([(row["number"], row["rounds"]) for row in rows], [(9, 0)])

    def test_rounds_count_valid_records_whatever_the_verdict(self):
        import os

        from korapy import reviewrecord

        with tempfile.TemporaryDirectory(prefix="korapy-activity-rounds-") as tmp:
            reviews = reviewrecord.reviews_dir("app", 9, sessions_root=tmp)
            os.makedirs(reviews, exist_ok=True)
            valid = [
                ("review-aaa.json", {"verdict": "approve", "reviewer": "r", "at": 1.0}),
                ("review-bbb.json", {"verdict": "block", "reviewer": "r", "at": 2.0}),
            ]
            for name, payload in valid:
                with open(os.path.join(reviews, name), "w", encoding="utf-8") as handle:
                    json.dump(payload, handle)
            with open(os.path.join(reviews, "review-bad.json"), "w", encoding="utf-8") as handle:
                handle.write("not json")
            with open(os.path.join(reviews, "notes.txt"), "w", encoding="utf-8") as handle:
                handle.write("ignore me")
            self.assertEqual(
                serve.count_review_rounds("app", 9, sessions_root=tmp),
                len(reviewrecord.all_records("app", 9, sessions_root=tmp)),
            )
            self.assertEqual(serve.count_review_rounds("app", 9, sessions_root=tmp), 2)


class ActivityFixtureContract(ServeCase):
    def test_fixture_mode_serves_the_fixture_activity_entry(self):
        doc = healthy_doc()
        activity = {
            "entries": [
                {
                    "project": "proj-a",
                    "source": "journal",
                    "at": "2026-01-01T10:00:00+00:00",
                    "holder": "agent-1",
                    "generation": 1,
                    "kind": "note",
                    "refs": [],
                    "text": "fixture one",
                }
            ],
            "shipped": [
                {
                    "repo": "app",
                    "number": 7,
                    "title": "seven",
                    "merged_at": 1767225600.0,
                    "rounds": 1,
                }
            ],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"activity": activity}, handle)
            path = handle.name
        try:
            fixture = serve.fixture_activity(path)
            server, _ = self.start_server(
                FakeBuilder(doc),
                projects_fn=canned_projects,
                journal_fn=lambda project: (_ for _ in ()).throw(
                    AssertionError("live journal read in fixture mode")
                ),
                events_fn=lambda project: (_ for _ in ()).throw(
                    AssertionError("live events read in fixture mode")
                ),
                shipped_fn=lambda: (_ for _ in ()).throw(
                    AssertionError("live shipped read in fixture mode")
                ),
                activity_fixture=fixture,
            )
            status, _, body = self.fetch(server, "GET", "/v1/activity")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["entries"], activity["entries"])
            self.assertEqual(payload["shipped"], activity["shipped"])
            self.assertEqual(payload["total"], 1)
        finally:
            import os

            os.unlink(path)

    def test_fixture_mode_since_boundary_is_inclusive(self):
        import datetime

        at = "2026-01-01T12:00:00+00:00"
        since = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
        activity = {
            "entries": [
                {
                    "project": "proj-a",
                    "source": "journal",
                    "at": at,
                    "holder": "agent-1",
                    "generation": 1,
                    "kind": "note",
                    "refs": [],
                    "text": "edge",
                },
                {
                    "project": "proj-a",
                    "source": "journal",
                    "at": "2026-01-01T10:00:00+00:00",
                    "holder": "agent-1",
                    "generation": 1,
                    "kind": "note",
                    "refs": [],
                    "text": "old",
                },
            ],
            "shipped": [],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"activity": activity}, handle)
            path = handle.name
        try:
            fixture = serve.fixture_activity(path)
            server, _ = self.start_server(
                FakeBuilder(healthy_doc()),
                activity_fixture=fixture,
            )
            status, _, body = self.fetch(server, "GET", f"/v1/activity?since={since}")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual([row["text"] for row in payload["entries"]], ["edge"])
        finally:
            import os

            os.unlink(path)

    def test_committed_fixture_serves_its_activity_entry(self):
        import os

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "docs", "assets", "dashboard-fixture.json")
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
        self.assertIn("activity", doc)
        fixture = serve.fixture_activity(path)
        server, _ = self.start_server(
            FakeBuilder(healthy_doc()),
            activity_fixture=fixture,
        )
        status, _, body = self.fetch(server, "GET", "/v1/activity")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["entries"], doc["activity"]["entries"])
        self.assertEqual(payload["shipped"], doc["activity"]["shipped"])
        self.assertEqual(payload["total"], len(doc["activity"]["entries"]))

    def test_fixture_activity_rejects_a_bad_file(self):
        with self.assertRaises(serve.ServeError):
            serve.fixture_activity("/nonexistent/activity-fixture.json")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            handle.write("not json")
            path = handle.name
        with self.assertRaises(serve.ServeError):
            serve.fixture_activity(path)

    def test_fixture_activity_without_activity_key_reads_empty(self):
        import os

        for doc in ({"other": 1}, {"activity": None}, {"activity": {"entries": "nope"}}):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
                json.dump(doc, handle)
                path = handle.name
            try:
                fixture = serve.fixture_activity(path)
            finally:
                os.unlink(path)
            self.assertEqual(fixture, {"entries": [], "shipped": []})
            server, _ = self.start_server(
                FakeBuilder(healthy_doc()),
                activity_fixture=fixture,
            )
            status, _, body = self.fetch(server, "GET", "/v1/activity")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["entries"], [])
            self.assertEqual(payload["shipped"], [])
            self.assertEqual(payload["total"], 0)

    def test_fixture_mode_drops_non_dict_rows(self):
        import datetime
        import os

        since = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc).timestamp()
        activity = {
            "entries": [
                "not-a-row",
                {
                    "project": "proj-a",
                    "source": "journal",
                    "at": "2026-01-01T12:00:00+00:00",
                    "holder": "agent-1",
                    "generation": 1,
                    "kind": "note",
                    "refs": [],
                    "text": "kept",
                },
                {
                    "project": "proj-a",
                    "source": "journal",
                    "holder": "agent-1",
                    "generation": 1,
                    "kind": "note",
                    "refs": [],
                    "text": "timeless",
                },
            ],
            "shipped": ["not-a-row"],
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
            json.dump({"activity": activity}, handle)
            path = handle.name
        try:
            fixture = serve.fixture_activity(path)
            server, _ = self.start_server(
                FakeBuilder(healthy_doc()),
                activity_fixture=fixture,
            )
            status, _, body = self.fetch(server, "GET", f"/v1/activity?since={since}")
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual([row["text"] for row in payload["entries"]], ["kept", "timeless"])
            self.assertEqual(payload["shipped"], [])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
