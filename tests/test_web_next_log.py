"""T12 (#854): the log view across projects in the new UI (host mode).

The Log view at `/next#/log` reads the merged `GET /v1/activity` feed
(newest first, every entry tagged with its project) and renders one
feed across projects: time, project, kind, ticket and text per entry,
shipped tickets with their check and rounds, a project filter that
defaults to all (the same segmented control shape as the Tickets
view), kind filter chips, and a "load older" pager that pages back
with the route's bounds while the DOM holds at most the documented
cap.

Offline: a real HTTP server on a loopback ephemeral port over the
fixture file plus canned activity, and source reads over the packaged
`korapy/web/next/` files. No `gh`, no network beyond loopback, no
real state dirs.
"""

import http.client
import json
import pathlib
import re
import threading
import unittest

from korapy import serve
from tests.test_serve import FakeBuilder, healthy_doc
from tests.test_web_next import STYLE_ATTR

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"


def next_bytes(name):
    from importlib import resources

    return resources.files("korapy").joinpath(f"web/next/{name}").read_bytes()


def api_text():
    from importlib import resources

    return resources.files("korapy").joinpath("web/api.js").read_text(encoding="utf-8")


class LogCase(unittest.TestCase):
    """A live loopback server per test, shut down on cleanup."""

    def start_server(self, build, **kwargs):
        kwargs.setdefault("quiet", True)
        server = serve.make_server(build=build, **kwargs)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.daemon = True
        thread.start()
        self.addCleanup(self._stop, server, thread)
        return server

    def _stop(self, server, thread):
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    def fetch(self, server, method, target, headers=None):
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, target, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()


class FixtureFeedContract(LogCase):
    """Over the fixture, the default view is not empty: entries from
    two projects in time order, plus the shipped list."""

    def payload(self):
        server = self.start_server(
            FakeBuilder(healthy_doc()),
            activity_fixture=serve.fixture_activity(str(FIXTURE)),
        )
        status, _, body = self.fetch(server, "GET", "/v1/activity")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_default_feed_is_not_empty(self):
        self.assertTrue(self.payload()["entries"])

    def test_default_feed_lists_two_projects(self):
        projects = {row.get("project") for row in self.payload()["entries"]}
        self.assertGreaterEqual(len(projects), 2)

    def test_default_feed_is_newest_first(self):
        stamps = [serve._activity_epoch(row.get("at")) for row in self.payload()["entries"]]
        stamps = [stamp for stamp in stamps if stamp is not None]
        self.assertGreater(len(stamps), 1)
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_each_entry_carries_time_project_kind_and_ticket(self):
        for row in self.payload()["entries"]:
            self.assertIsInstance(row.get("at"), str, row)
            self.assertIsInstance(row.get("project"), str, row)
            self.assertIn("source", row, row)
            self.assertIn("kind", row, row)
            if row["source"] == "journal":
                self.assertIn("text", row, row)
                self.assertIsInstance(row.get("refs"), list, row)
            elif row["source"] == "event":
                self.assertIn("ref", row, row)

    def test_shipped_carries_merge_time_and_rounds(self):
        payload = self.payload()
        self.assertTrue(payload["shipped"], "the default view shows shipped tickets")
        for row in payload["shipped"]:
            self.assertEqual(
                set(row),
                {"repo", "number", "title", "merged_at", "rounds"},
                row,
            )


class ActivityAccess(unittest.TestCase):
    """The shared access names the paging the view needs: page and cap
    constants plus one loader hitting the merged route. Paging
    requests stay inside the route's bounds."""

    def test_page_and_cap_are_pinned(self):
        api = api_text()
        self.assertIn("export const ACTIVITY_PAGE = 100;", api)
        self.assertIn("export const ACTIVITY_CAP = 300;", api)

    def test_page_and_cap_fit_inside_the_route_bounds(self):
        from korapy.serve import ACTIVITY_LIMIT_DEFAULT, ACTIVITY_LIMIT_MAX

        api = api_text()
        page_match = re.search(r"export const ACTIVITY_PAGE = (\d+);", api)
        cap_match = re.search(r"export const ACTIVITY_CAP = (\d+);", api)
        max_match = re.search(r"export const ACTIVITY_LIMIT_MAX = (\d+);", api)
        self.assertIsNotNone(page_match)
        self.assertIsNotNone(cap_match)
        self.assertIsNotNone(max_match)
        assert page_match is not None and cap_match is not None and max_match is not None
        page = int(page_match.group(1))
        cap = int(cap_match.group(1))
        # The client ceiling repeats the route maximum (the server
        # clamps, so the copies only have to agree): pin equality.
        self.assertEqual(int(max_match.group(1)), ACTIVITY_LIMIT_MAX)
        self.assertLessEqual(page, ACTIVITY_LIMIT_DEFAULT)
        self.assertLessEqual(cap, ACTIVITY_LIMIT_MAX)
        self.assertLessEqual(page, cap)

    def test_dom_cap_has_a_single_implementation(self):
        app = next_bytes("app.js").decode("utf-8")
        self.assertIn("capActivity(", app)
        api = api_text()
        at = api.find("export function capActivity(")
        self.assertGreater(at, -1)
        body = api[at : api.find("\n}\n", at)]
        self.assertIn("ACTIVITY_CAP", body)

    def test_loader_hits_the_merged_route_newest_first(self):
        api = api_text()
        at = api.find("export function loadActivity(")
        self.assertGreater(at, -1)
        body = api[at : api.find("\n}\n", at)]
        self.assertIn('"/v1/activity?"', body)
        self.assertIn('params.set("limit"', body)
        self.assertIn('params.set("since"', body)
        self.assertNotIn("project=", body)


class LogViewSources(unittest.TestCase):
    """The view renders the feed: filters, entries, shipped, paging,
    and the empty states, all as text nodes in shipped components."""

    def app(self):
        return next_bytes("app.js").decode("utf-8")

    def test_log_route_parses_project_and_kind(self):
        app = self.app()
        self.assertIn("#/log", app)
        self.assertIn("logProject", app)
        self.assertIn("logKind", app)

    def test_project_filter_defaults_to_all_in_a_segmented_control(self):
        app = self.app()
        self.assertIn('logFilterGroup("Project"', app)
        self.assertIn('setAttribute("aria-label", label)', app)
        self.assertIn('"All"', app)
        self.assertIn("aria-pressed", app)
        self.assertIn('setAttribute("class", "seg")', app)
        self.assertIn('setAttribute("role", "group")', app)
        self.assertIn('setAttribute("class", "eyebrow")', app)

    def test_log_card_uses_the_sheet_head_body_and_foot(self):
        app = self.app()
        for cls in ("card__head", "card__body", "card__foot"):
            self.assertIn('setAttribute("class", "%s")' % cls, app)

    def test_shipped_rows_use_the_sheet_row_anatomy(self):
        app = self.app()
        self.assertIn('setAttribute("class", "rows")', app)
        self.assertIn('setAttribute("class", "row")', app)
        self.assertIn('"row__label ref"', app)
        self.assertIn('"row__text"', app)
        self.assertIn('"row__value"', app)

    def test_kind_filter_chips_cover_the_loaded_kinds(self):
        app = self.app()
        self.assertIn('logFilterGroup("Kind"', app)
        self.assertIn("logKinds(", app)

    def test_entries_show_time_project_kind_ticket_and_text(self):
        app = self.app()
        for token in ("logTime", "logProject", "logKind", "logTicket", "logText"):
            self.assertIn(token, app, token)
        self.assertIn('createElement("time")', app)
        self.assertIn('"ref"', app)

    def test_shipped_carries_a_check_glyph_and_rounds(self):
        app = self.app()
        self.assertIn("logShipped", app)
        self.assertIn('data-status", "ok"', app)
        self.assertIn("rounds", app)

    def test_load_older_pages_back_within_the_dom_cap(self):
        app = self.app()
        self.assertIn("load older", app)
        self.assertIn("ACTIVITY_PAGE", app)
        self.assertIn("ACTIVITY_CAP", app)
        self.assertIn("logLimit", app)

    def test_paging_requests_use_the_route_bounds(self):
        app = self.app()
        self.assertIn("ACTIVITY_LIMIT_MAX", app)

    def test_load_older_grows_toward_the_route_maximum(self):
        app = self.app()
        at = app.find("logState.logLimit = Math.min(")
        self.assertGreater(at, -1)
        growth = app[at : app.find(");", at)]
        self.assertIn("logState.logLimit + ACTIVITY_PAGE", growth)
        self.assertIn("ACTIVITY_LIMIT_MAX", growth)
        self.assertNotIn("ACTIVITY_CAP", growth)

    def test_rendered_feed_is_windowed_to_the_dom_cap(self):
        self.assertIn("capActivity(shown)", self.app())

    def test_load_older_hides_once_the_limit_is_at_its_maximum(self):
        self.assertIn("logState.logLimit < ACTIVITY_LIMIT_MAX", self.app())

    def test_stale_loads_never_overwrite_the_newer_feed(self):
        app = self.app()
        self.assertIn("logLoadSeq", app)
        self.assertIn("seq !== logLoadSeq", app)

    def test_missing_rounds_read_as_words(self):
        app = self.app()
        self.assertIn('"no rounds"', app)
        self.assertIn("Number.isFinite", app)

    def test_empty_states_use_the_sheet_empty_block(self):
        app = self.app()
        self.assertIn('"empty"', app)
        self.assertIn("No log entries yet.", app)
        self.assertIn("No entries match these filters.", app)

    def test_unknown_project_reads_as_text(self):
        app = self.app()
        self.assertIn("Unknown project", app)

    def test_failed_poll_reads_as_text_and_retries(self):
        app = self.app()
        self.assertIn("Cannot load the log right now; the next poll retries.", app)

    def test_failed_log_retries_on_the_next_poll(self):
        app = self.app()
        self.assertIn("(logState.loaded || logState.failed)", app)

    def test_unauthorized_log_load_fails_and_rerenders(self):
        app = self.app()
        at = app.find("async function refreshLog()")
        self.assertGreater(at, -1)
        at = app.find("reply.status === 401", at)
        self.assertGreater(at, -1)
        branch = app[at : app.find("return;", at)]
        self.assertIn("logState.failed = true", branch)
        self.assertIn('view === "log"', branch)
        self.assertIn("render()", branch)

    def test_filtered_count_reports_the_match_count(self):
        app = self.app()
        at = app.find("matchCount = filtersActive ? shown.length")
        self.assertGreater(at, -1)
        self.assertIn("filtersActive", app[app.find("const filtersActive") : at])

    def test_filtered_count_admits_more_while_paging(self):
        app = self.app()
        at = app.find("matches so far.")
        self.assertGreater(at, -1)
        window = app[max(0, at - 800) : at]
        self.assertIn("filtersActive", window)
        self.assertIn("logState.logLimit < logState.total", window)

    def test_log_view_keeps_landmarks_and_headings(self):
        app = self.app()
        self.assertIn('textEl("h1", "Log")', app)
        self.assertIn("aria-label", app)
        self.assertIn('createElement("section")', app)

    def test_log_imports_share_the_single_resolvers(self):
        app = self.app()
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\.\./api\.js"', app)
        self.assertTrue(imports, "app.js imports from ../api.js")
        names = " ".join(imports)
        for name in (
            "nextDelay",
            "TOKEN_KEY",
            "ACTIVITY_PAGE",
            "ACTIVITY_CAP",
            "ACTIVITY_LIMIT_MAX",
            "capActivity",
            "loadActivity",
        ):
            self.assertIn(name, names, name)
        self.assertIsNone(re.search(r"(const|let|var)\s+ACTIVITY_(PAGE|CAP|LIMIT_MAX)\s*=", app))

    def test_no_new_storage_keys_for_log_filters(self):
        found = set()
        for name in ("app.js", "words.js", "theme.js", "index.html"):
            text = next_bytes(name).decode("utf-8")
            found.update(re.findall(r"korapy\.[A-Za-z_]+", text))
        self.assertEqual(found, {"korapy.theme"})

    def test_data_reaches_the_dom_as_text_nodes_only(self):
        app = self.app()
        self.assertNotIn("innerHTML", app)
        self.assertNotIn(".style", app)
        # The shared STYLE_ATTR resolver: a plain "style=" substring
        # misses `style =` and `STYLE=` variants the next guard trips
        # on, so this guard routes through the same fact.
        self.assertIsNone(STYLE_ATTR.search(app), "no inline style attribute in app.js")


if __name__ == "__main__":
    unittest.main()
