"""The board schema cache: `board.schema_max_age_s` gates a live refresh.

A board step that fetched its schema on every pass spent one GraphQL
call per repo per pass on definitions that rarely change. The schema
is now cached in the board store with a `fetched_at` stamp: a pass
whose cached entry is still within `board.schema_max_age_s` reuses
it with no call, and only a missing, corrupt or stale entry reads
live (a live failure past the bound degrades exactly as it does
today, through the caller's outage line). Fakes only: a counting
tracker plus a temporary store, no network, no real state dir.
"""

import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from korapy import board, settings, sync
from korapy import tracker as iface
from korapy.github.board import BoardSchema, FieldDef

REPO = "example/demo"
T0 = 1_800_000_100.0


def schema():
    return BoardSchema(
        project_id="PVT_1",
        fields={
            "board_status": FieldDef(
                id="F_wf", kind="single_select", options={"opt-a": "Available"}
            )
        },
    )


class SchemaTracker:
    """A tracker double counting its schema reads, scripted to answer or fail."""

    def __init__(self, result=None, error=None):
        self.result = result if result is not None else schema()
        self.error = error
        self.schema_calls = 0

    def board_schema(self):
        self.schema_calls += 1
        if self.error is not None:
            raise self.error
        return self.result


def open_store(tmp):
    store = board.open_store(os.path.join(tmp, "board.sqlite"))
    return store


class SchemaMaxAgeLimitTest(unittest.TestCase):
    def test_the_default_is_the_registered_setting(self):
        settings._load_providers()
        self.assertEqual(settings.REGISTRY["board.schema_max_age_s"].default, 3600)
        self.assertEqual(sync.schema_max_age_limit(), 3600)

    def test_the_limit_resolves_the_host_setting(self):
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "10"}):
            self.assertEqual(sync.schema_max_age_limit(), 10)
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "0"}):
            self.assertEqual(sync.schema_max_age_limit(), 0)

    def test_a_broken_schema_age_setting_is_a_configuration_error(self):
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            with self.assertRaises(settings.SettingsError):
                sync.schema_max_age_limit()

    def test_the_limit_resolves_the_project_file(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-root-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("[board]\nschema_max_age_s = 10\n")
        with mock.patch.dict(os.environ):
            os.environ.pop("KORAPY_BOARD_SCHEMA_MAX_AGE_S", None)
            self.assertEqual(sync.schema_max_age_limit(tmp.name), 10)

    def test_a_broken_project_file_value_is_a_configuration_error(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-root-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[board]\nschema_max_age_s = "many"\n')
        with mock.patch.dict(os.environ):
            os.environ.pop("KORAPY_BOARD_SCHEMA_MAX_AGE_S", None)
            with self.assertRaises(settings.SettingsError):
                sync.schema_max_age_limit(tmp.name)


class BoardSchemaStoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name

    def test_a_missing_entry_reads_as_none(self):
        with open_store(self.tmp) as store:
            self.assertIsNone(store.board_schema_get(REPO))

    def test_put_then_get_round_trips_with_its_stamp(self):
        with open_store(self.tmp) as store:
            store.board_schema_put(REPO, sync.schema_payload(schema()), T0)
            payload, fetched_at = store.board_schema_get(REPO)
            self.assertEqual(fetched_at, T0)
            self.assertEqual(sync.schema_from_payload(payload), schema())

    def test_put_overwrites_the_earlier_entry(self):
        other = BoardSchema(project_id="PVT_2", fields={})
        with open_store(self.tmp) as store:
            store.board_schema_put(REPO, sync.schema_payload(schema()), T0)
            store.board_schema_put(REPO, sync.schema_payload(other), T0 + 10)
            payload, fetched_at = store.board_schema_get(REPO)
            self.assertEqual(fetched_at, T0 + 10)
            self.assertEqual(sync.schema_from_payload(payload), other)

    def test_a_corrupt_entry_is_a_store_error(self):
        with open_store(self.tmp) as store:
            store.board_schema_put(REPO, {"project_id": "PVT_1", "fields": {}}, T0)
            raw = sqlite3.connect(os.path.join(self.tmp, "board.sqlite"))
            try:
                raw.execute(
                    "UPDATE board_schemas SET payload=? WHERE repo=?",
                    ("{{{broken", REPO),
                )
                raw.commit()
            finally:
                raw.close()
            with self.assertRaises(board.StoreError):
                store.board_schema_get(REPO)

    def test_entries_survive_a_reopen(self):
        with open_store(self.tmp) as store:
            store.board_schema_put(REPO, sync.schema_payload(schema()), T0)
        with open_store(self.tmp) as store:
            payload, fetched_at = store.board_schema_get(REPO)
            self.assertEqual(fetched_at, T0)
            self.assertEqual(sync.schema_from_payload(payload), schema())

    def test_a_version_6_store_migrates_forward_keeping_cursors(self):
        path = os.path.join(self.tmp, "board.sqlite")
        with open_store(self.tmp) as store:
            store.set_cursor(REPO, sync.CURSOR_NAME, "cursor-1")
        raw = sqlite3.connect(path)
        try:
            raw.execute("DROP TABLE board_schemas")
            raw.execute("PRAGMA user_version=6")
            raw.commit()
        finally:
            raw.close()
        with open_store(self.tmp) as store:
            self.assertEqual(board.SCHEMA_VERSION, 10)
            self.assertEqual(store.get_cursor(REPO, sync.CURSOR_NAME), "cursor-1")
            self.assertIsNone(store.board_schema_get(REPO))
            store.board_schema_put(REPO, sync.schema_payload(schema()), T0)
            payload, _ = store.board_schema_get(REPO)
            self.assertEqual(sync.schema_from_payload(payload), schema())

    def test_rename_moves_the_cached_schemas_with_their_repo(self):
        with open_store(self.tmp) as store:
            store.board_schema_put(REPO, sync.schema_payload(schema()), T0)
            counts = store.rename_repo(REPO, "example/other")
            self.assertEqual(counts["board_schemas"], 1)
            self.assertIsNone(store.board_schema_get(REPO))
            payload, fetched_at = store.board_schema_get("example/other")
            self.assertEqual(fetched_at, T0)
            self.assertEqual(sync.schema_from_payload(payload), schema())


class CachedBoardSchemaTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.db_path = os.path.join(tmp.name, "board.sqlite")
        self.store = open_store(tmp.name)
        self.addCleanup(self.store.close)

    def test_a_missing_entry_fetches_live_and_stores_it(self):
        tracker = SchemaTracker()
        found = sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        self.assertEqual(found, schema())
        self.assertEqual(tracker.schema_calls, 1)
        payload, fetched_at = self.store.board_schema_get(REPO)
        self.assertEqual(fetched_at, T0)
        self.assertEqual(sync.schema_from_payload(payload), schema())

    def test_a_fresh_entry_costs_no_call(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        other = SchemaTracker(error=iface.TrackerError("must not be called"))
        found = sync.cached_board_schema(self.store, other, REPO, now=T0 + 3599)
        self.assertEqual(found, schema())
        self.assertEqual(other.schema_calls, 0)

    def test_the_bound_itself_is_still_fresh(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        other = SchemaTracker(error=iface.TrackerError("must not be called"))
        found = sync.cached_board_schema(self.store, other, REPO, now=T0 + 3600)
        self.assertEqual(found, schema())
        self.assertEqual(other.schema_calls, 0)

    def test_a_stale_entry_refreshes_live(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        refreshed = BoardSchema(project_id="PVT_9", fields={})
        other = SchemaTracker(result=refreshed)
        found = sync.cached_board_schema(self.store, other, REPO, now=T0 + 3601)
        self.assertEqual(found, refreshed)
        self.assertEqual(other.schema_calls, 1)
        payload, fetched_at = self.store.board_schema_get(REPO)
        self.assertEqual(fetched_at, T0 + 3601)
        self.assertEqual(sync.schema_from_payload(payload), refreshed)

    def test_an_explicit_max_age_beats_the_setting(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        other = SchemaTracker()
        sync.cached_board_schema(self.store, other, REPO, now=T0 + 5, max_age=10)
        self.assertEqual(other.schema_calls, 0)
        third = SchemaTracker()
        sync.cached_board_schema(self.store, third, REPO, now=T0 + 5, max_age=4)
        self.assertEqual(third.schema_calls, 1)

    def test_a_corrupt_entry_heals_with_a_live_read(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        raw = sqlite3.connect(self.db_path)
        try:
            raw.execute("UPDATE board_schemas SET payload=? WHERE repo=?", ("{{{broken", REPO))
            raw.commit()
        finally:
            raw.close()
        other = SchemaTracker()
        found = sync.cached_board_schema(self.store, other, REPO, now=T0 + 1)
        self.assertEqual(found, schema())
        self.assertEqual(other.schema_calls, 1)

    def test_a_live_failure_past_the_bound_reaches_the_caller(self):
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        failing = SchemaTracker(error=iface.TrackerError("board unreachable: gone"))
        with self.assertRaises(iface.TrackerError):
            sync.cached_board_schema(self.store, failing, REPO, now=T0 + 3601)
        self.assertEqual(failing.schema_calls, 1)

    def test_a_broken_setting_is_a_configuration_error(self):
        with mock.patch.dict(os.environ, {"KORAPY_BOARD_SCHEMA_MAX_AGE_S": "many"}):
            with self.assertRaises(settings.SettingsError):
                sync.cached_board_schema(self.store, SchemaTracker(), REPO, now=T0)

    def test_a_cache_write_failure_keeps_the_live_schema(self):
        tracker = SchemaTracker()
        with mock.patch.object(
            self.store, "board_schema_put", side_effect=board.StoreError("locked")
        ):
            found = sync.cached_board_schema(self.store, tracker, "example/other", now=T0)
        self.assertEqual(found, schema())
        self.assertEqual(tracker.schema_calls, 1)
        # Nothing was stored, so the next pass reads live again.
        found = sync.cached_board_schema(self.store, tracker, "example/other", now=T0 + 1)
        self.assertEqual(found, schema())
        self.assertEqual(tracker.schema_calls, 2)

    def test_entries_are_independent_per_repo(self):
        other = "example/other"
        tracker = SchemaTracker()
        sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        refreshed = BoardSchema(project_id="PVT_9", fields={})
        second = SchemaTracker(result=refreshed)
        found = sync.cached_board_schema(self.store, second, other, now=T0 + 3600)
        self.assertEqual(found, refreshed)
        # The first repo's entry is still fresh: no further call for it.
        third = SchemaTracker(error=iface.TrackerError("must not be called"))
        self.assertEqual(sync.cached_board_schema(self.store, third, REPO, now=T0 + 3600), schema())
        self.assertEqual(third.schema_calls, 0)

    def test_a_future_field_kind_refreshes_every_pass(self):
        future = BoardSchema(
            project_id="PVT_1",
            fields={"board_status": FieldDef(id="F_wf", kind="multi_select", options={})},
        )
        tracker = SchemaTracker(result=future)
        first = sync.cached_board_schema(self.store, tracker, REPO, now=T0)
        self.assertEqual(first, future)
        # The stored payload never validates, so every pass reads live.
        second = sync.cached_board_schema(self.store, tracker, REPO, now=T0 + 1)
        self.assertEqual(second, future)
        self.assertEqual(tracker.schema_calls, 2)


class BoardStepCacheTest(unittest.TestCase):
    """Two board steps over one store fetch the schema once, not per pass."""

    def test_the_second_step_reuses_the_cached_schema(self):
        from tests.test_board_wiring import FakeBoardTracker
        from tests.test_tracker import reading
        from korapy import syncli

        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-")
        self.addCleanup(tmp.cleanup)
        with board.open_store(os.path.join(tmp.name, "board.sqlite")) as store:
            tracker = FakeBoardTracker(
                items=[reading(repo=REPO, number=7, updated_at=T0)],
                board_items=[reading(repo=REPO, number=7, updated_at=T0)],
            )
            first = syncli._board_step(store, tracker, REPO, operators=["alice"], now=T0)
            second = syncli._board_step(store, tracker, REPO, operators=["alice"], now=T0 + 100)
            self.assertEqual(first.errors, ())
            self.assertEqual(second.errors, ())
            self.assertEqual([call for call in tracker.board_calls if call == "schema"], ["schema"])

    def test_a_project_file_override_reaches_the_board_step(self):
        from tests.test_board_wiring import FakeBoardTracker
        from tests.test_tracker import reading
        from korapy import syncli

        tmp = tempfile.TemporaryDirectory(prefix="korapy-board-schema-root-")
        self.addCleanup(tmp.cleanup)
        with open(os.path.join(tmp.name, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write("[board]\nschema_max_age_s = 10\n")
        with mock.patch.dict(os.environ):
            os.environ.pop("KORAPY_BOARD_SCHEMA_MAX_AGE_S", None)
            with board.open_store(os.path.join(tmp.name, "board.sqlite")) as store:
                tracker = FakeBoardTracker(
                    items=[reading(repo=REPO, number=7, updated_at=T0)],
                    board_items=[reading(repo=REPO, number=7, updated_at=T0)],
                )
                first = syncli._board_step(
                    store, tracker, REPO, operators=["alice"], now=T0, root=tmp.name
                )
                second = syncli._board_step(
                    store, tracker, REPO, operators=["alice"], now=T0 + 3600, root=tmp.name
                )
                self.assertEqual(first.errors, ())
                self.assertEqual(second.errors, ())
                # The host default (3600) would reuse the entry at the
                # bound; the project file's 10 seconds refreshes it.
                self.assertEqual(
                    [call for call in tracker.board_calls if call == "schema"],
                    ["schema", "schema"],
                )


if __name__ == "__main__":
    unittest.main()
