"""T9 (#851): the agent pane with live peek at /next#/a/<id>.

The pane shows one agent's facts (doing, stage, running for and last
output age, model, runtime and profile, project), three buttons (pause
peek, open ticket, copy link) and the peek from GET /v1/peek, polled
every 3 s only while the pane is open and the page visible. An unknown
id states that the agent is no longer listed; a not-available peek
states that there is no session to peek.

Offline: a real HTTP server on a loopback ephemeral port, spoken to
with http.client, plus source reads over the packaged
korapy/web/next/ files. No gh, no network beyond loopback, no real
state dirs.
"""

import http.client
import json
import pathlib
import re
import threading
import unittest
from importlib import resources

from korapy import serve, webui
from tests.test_web_next import STYLE_ATTR, js_body, next_bytes, next_text

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"

NEXT_AGENT_FILES = ("app.js", "agent.js", "words.js", "theme.js", "index.html")

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)


class NextAgentCase(unittest.TestCase):
    """A live loopback server per test, shut down on cleanup."""

    def start_server(self, build, **kwargs):
        kwargs.setdefault("quiet", True)
        server = serve.make_server(build=build, **kwargs)
        # The routes serve the last good build: warm it before
        # listening, the way `cmd_serve` does.
        server.state.rebuild()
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

    def start_fixture_server(self):
        return self.start_server(
            serve.fixture_build(str(FIXTURE)),
            peek_fn=serve.fixture_peek(str(FIXTURE)),
        )


class NextAgentAssets(unittest.TestCase):
    def test_agent_js_enters_the_table_with_exact_content_type(self):
        assets = webui.load_assets()
        self.assertIn("/ui/next/agent.js", assets)
        asset = assets["/ui/next/agent.js"]
        self.assertEqual(asset.content_type, "text/javascript; charset=utf-8")
        self.assertTrue(asset.data)
        asset.data.decode("utf-8")

    def test_agent_js_etag_is_the_truncated_content_hash(self):
        assets = webui.load_assets()
        asset = assets["/ui/next/agent.js"]
        import hashlib

        want = '"' + hashlib.sha256(asset.data).hexdigest()[:32] + '"'
        self.assertEqual(asset.etag, want)

    def test_shell_loads_the_agent_module_through_app(self):
        app = next_text("app.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', app)
        self.assertTrue(imports, "app.js imports from ./agent.js")


class NextAgentServing(NextAgentCase):
    def test_agent_js_serves_with_security_headers(self):
        server = self.start_server(lambda: {"schema_version": 1})
        status, headers, body = self.fetch(server, "GET", "/ui/next/agent.js")
        self.assertEqual(status, 200)
        self.assertEqual(body, next_bytes("agent.js"))
        self.assertEqual(headers.get("Content-Type"), "text/javascript; charset=utf-8")
        self.assertEqual(headers.get("Content-Security-Policy"), CSP)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-cache")
        self.assertIn("ETag", headers)

    def test_agent_js_rejects_post(self):
        server = self.start_server(lambda: {"schema_version": 1})
        status, _, body = self.fetch(server, "POST", "/ui/next/agent.js")
        self.assertEqual(status, 405)
        self.assertIn("error", json.loads(body))


class NextAgentSourceDiscipline(unittest.TestCase):
    def test_no_dangerous_sinks_or_external_references(self):
        for name in ("agent.js", "app.js"):
            text = next_text(name)
            self.assertNotIn("innerHTML", text, name)
            self.assertNotIn("eval(", text, name)
            self.assertNotIn("document.write", text, name)
            # The SVG namespace names the XML dialect for element
            # creation only; no request ever uses it.
            text = text.replace("http://www.w3.org/2000/svg", "")
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)

    def test_no_inline_style_vector(self):
        text = next_text("agent.js")
        self.assertNotIn(".style", text)
        # The shared STYLE_ATTR resolver: a plain "style=" substring
        # misses `style =` and `STYLE=` variants the next guard trips
        # on, so this guard routes through the same fact.
        self.assertIsNone(STYLE_ATTR.search(text), "no inline style attribute in agent.js")

    def test_peek_cadence_has_a_single_resolver(self):
        agent = next_text("agent.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\.\./api\.js"', agent)
        self.assertTrue(imports, "agent.js imports from ../api.js")
        self.assertIn("PEEK_POLL_MS", " ".join(imports))
        self.assertIsNone(re.search(r"(const|let|var)\s+PEEK_POLL_MS\s*=", agent))
        self.assertNotIn("3000", agent)

    def test_peek_fetch_goes_through_the_one_loader(self):
        agent = next_text("agent.js")
        self.assertIn("loadPeek(", agent)
        self.assertNotIn("fetch(", agent)

    def test_snapshot_now_is_the_only_clock(self):
        agent = next_text("agent.js")
        self.assertNotIn("Date.now()", agent)
        self.assertNotIn("Date.parse(", agent)
        self.assertIn("nowS", agent)

    def test_agent_js_never_touches_storage(self):
        agent = next_text("agent.js")
        self.assertNotIn("localStorage", agent)
        self.assertNotIn("korapy.token", agent)

    def test_status_words_come_from_the_words_table(self):
        agent = next_text("agent.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./words\.js"', agent)
        self.assertTrue(imports, "agent.js imports from ./words.js")
        self.assertIn("AGENT_STATUSES", " ".join(imports))

    def test_no_client_side_classifier(self):
        agent = next_text("agent.js")
        # The status word is decided on the server: no classifier, no
        # quiet bound and no fallback constant may live in this module.
        self.assertNotIn("agentStatus", agent)
        self.assertNotIn("quietBound", agent)
        self.assertNotIn("QUIET_AFTER_S", agent)

    def test_status_reader_keys_on_nothing_but_the_server_word(self):
        agent = next_text("agent.js")
        # The one shared reader passes the server word through: it may
        # read row.status, never the snapshot facts the server decided
        # from, so no second classifier can hide behind it.
        self.assertIn("export function rowStatus(", agent)
        body = js_body(agent, "export function rowStatus(")
        self.assertIn("row.status", body)
        for key in ("row.state", "row.derived", "row.idle_s", "row.command", "stale_s"):
            self.assertNotIn(key, body, key)

    def test_pane_status_reads_the_server_word(self):
        agent = next_text("agent.js")
        # The pane renders what the server sent; the shell and the Home
        # view agree because they share this one reader.
        for signature in (
            "export function buildAgentPane(",
            "export function updateAgentPane(",
        ):
            body = js_body(agent, signature)
            self.assertIn("rowStatus(", body, signature)
            self.assertNotIn("quietBound", body, signature)

    def test_peek_text_lands_as_text_nodes_only(self):
        body = js_body(next_text("agent.js"), "export function renderPeekLines(")
        self.assertIn("textContent", body)
        self.assertIn("createTextNode", body)

    def test_peek_poll_stops_when_the_pane_closes(self):
        agent = next_text("agent.js")
        stop = js_body(agent, "export function stopPeek(")
        self.assertIn("clearInterval", stop)
        self.assertIn("removeEventListener", stop)
        self.assertIn("visibilitychange", agent)
        app = next_text("app.js")
        self.assertIn("stopPeek(", app)

    def test_peek_polls_on_the_shared_cadence_while_visible(self):
        body = js_body(next_text("agent.js"), "export function startPeek(")
        self.assertIn("setInterval(", body)
        self.assertIn("PEEK_POLL_MS", body)
        self.assertIn("document.hidden", body)

    def test_pause_names_both_states(self):
        for label in ('"Pause peek"', '"Resume peek"'):
            self.assertIn(label, next_text("agent.js"))

    def test_miss_wordings_are_stated_in_words(self):
        agent = next_text("agent.js")
        self.assertIn('"this agent is no longer listed"', agent)
        self.assertIn('"no session to peek"', agent)
        self.assertIn('"no ticket, no peek"', agent)

    def test_facts_block_names_every_scope_field(self):
        agent = next_text("agent.js")
        for label in ('"Doing"', '"Stage"', '"Running for"', '"Model"', '"Project"'):
            self.assertIn(label, agent)

    def test_buttons_link_the_ticket_and_copy_the_link(self):
        agent = next_text("agent.js")
        self.assertIn('"Open ticket"', agent)
        self.assertIn('"Copy link"', agent)
        self.assertIn('"#/t/"', agent)
        self.assertIn("clipboard", agent)

    def test_ticket_ref_format_has_a_single_owner(self):
        agent = next_text("agent.js")
        self.assertIn("export function ticketRefOf(", agent)
        app = next_text("app.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', app)
        self.assertTrue(imports, "app.js imports from ./agent.js")
        self.assertIn("ticketRefOf", " ".join(imports))
        self.assertNotIn("function ticketRef(", app)

    def test_peek_cadence_label_derives_from_the_shared_cadence(self):
        body = js_body(next_text("agent.js"), "export function buildAgentPane(")
        self.assertIn("PEEK_POLL_MS", body)
        self.assertIn("s while open", body)
        self.assertNotIn('"every 3 s while open"', body)

    def test_escape_closes_the_pane_and_returns_focus(self):
        app = next_text("app.js")
        self.assertIn('"Escape"', app)
        self.assertIn(".focus()", app)
        self.assertIn("stopPeek(", app)

    def test_router_still_covers_the_section_3_agent_route(self):
        app = next_text("app.js")
        self.assertIn('"#/a/"', app)

    def test_pane_carries_the_sheet_and_wide_classes(self):
        body = js_body(next_text("agent.js"), "export function buildAgentPane(")
        self.assertIn('"card pane pane--sheet pane--wide"', body)

    def test_escape_returns_focus_to_the_row_by_id(self):
        app = next_text("app.js")
        route = js_body(app, "function renderAgentRoute(route)")
        self.assertIn("agentOpenerId = route.id", route)
        self.assertNotIn("activeElement", route)
        self.assertNotIn("isConnected", app)
        self.assertIn("pendingAgentFocus = agentOpenerId", app)
        focus = js_body(app, "function focusAgentRow()")
        self.assertIn("data-agent-id", focus)
        self.assertIn("CSS.escape(id)", focus)
        self.assertIn(".focus()", focus)

    def test_log_focus_restore_escapes_its_key(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderLogInto")
        self.assertIn("data-log-focus", body)
        self.assertIn("CSS.escape(focusKey)", body)

    def test_opener_id_clears_on_miss_and_leave(self):
        app = next_text("app.js")
        route = js_body(app, "function renderAgentRoute(route)")
        self.assertEqual(route.count("agentOpenerId = null"), 2)
        leave = js_body(app, "function leaveAgentPane()")
        self.assertIn("agentOpenerId = null", leave)

    def test_pane_buttons_keep_phone_tap_height(self):
        body = js_body(next_text("agent.js"), "export function buildAgentPane(")
        self.assertIn('"btn"', body)
        self.assertNotIn('"btn btn--sm"', body)
        self.assertNotIn("btn--sm btn--ghost", body)

    def test_stamped_lines_share_the_pane_age_wording(self):
        from tests.test_web_next import function_body

        app = next_text("app.js")
        agent = next_text("agent.js")
        # The stamped lines share the pane's age words through stampAgo.
        # A stamped line quoting a second wording must fail here.
        self.assertNotIn("formatStampAge", app)
        self.assertNotIn("coexist by decision", app)
        self.assertNotIn("function stampAgo(", app)
        bridge = function_body(agent, "stampAgo")
        self.assertIn("formatAgo(", bridge)
        self.assertIn('"not reported"', bridge)
        self.assertIn("Math.max(0,", bridge)
        # Fresh stamped reads render "0 s ago" through the clamp, never
        # the retired fmt.js "just now" wording.
        self.assertNotIn("just now", app)
        self.assertIn("stampAgo", app)
        note = function_body(app, "providerReadNote")
        self.assertIn("stampAgo(readAt, nowMs)", note)
        self.assertIn("last pass ", app)
        self.assertIn("stampAgo(lastPass, nowMs)", app)
        self.assertIn("stampAgo(ticket.since * 1000, nowMs)", app)

    def test_refs_carry_no_dead_ticketed_field(self):
        self.assertNotIn("ticketed:", next_text("agent.js"))

    def test_ticketless_pane_disables_the_pause_button(self):
        body = js_body(next_text("agent.js"), "export function buildAgentPane(")
        null_branch = body.find("if (ref === null) {")
        self.assertGreater(null_branch, -1)
        window = body[null_branch : null_branch + 400]
        self.assertIn("pauseButton.disabled = true", window)

    def test_id_segments_are_decoded_off_the_hash(self):
        app = next_text("app.js")
        route = js_body(app, "function parseRoute(raw)")
        self.assertIn('view: "agent", id: decodeSegment(raw)', route)
        self.assertIn('view: "ticket", repo: decodeSegment(parts[0])', route)
        self.assertIn("decodeURIComponent(raw)", js_body(app, "function decodeSegment(raw)"))

    def test_ticket_links_share_one_encoding_builder(self):
        agent = next_text("agent.js")
        builder = js_body(agent, "export function ticketHash(")
        self.assertIn("encodeURIComponent(String(repo))", builder)
        self.assertEqual(agent.count('"#/t/"'), 1)
        app = next_text("app.js")
        self.assertNotIn("function ticketHash(", app)
        # The router reads the prefix; no shell link builds it by hand.
        self.assertNotIn('"#/t/" +', app)

    def test_every_pane_status_draws_a_glyph(self):
        words = re.search(r"AGENT_STATUSES = \{(.*?)\n\}", next_text("words.js"), re.DOTALL)
        assert words is not None
        statuses = re.findall(r'^  "([a-z]+)":', words.group(1), re.MULTILINE)
        self.assertIn("running", statuses)
        css = next_text("components.css")
        # `unknown` is what rowStatus reads for a word outside the table.
        for status in [*statuses, "unknown"]:
            with self.subTest(status=status):
                rule = re.search(
                    r'\.status\[data-status="' + status + r'"\]::before[^{]*\{([^}]*)\}', css
                )
                assert rule is not None, "no glyph rule for " + status
                self.assertIn("content:", rule.group(1))

    def test_stampless_peek_line_reads_as_its_text_alone(self):
        agent = next_text("agent.js")
        clock = js_body(agent, "export function wallTime(")
        self.assertNotIn('"unknown"', clock)
        # An unreadable stamp reads null, never the stamp itself.
        self.assertRegex(clock, r"match === null\) \{\s*return null;")
        lines = js_body(agent, "export function renderPeekLines(")
        guard = lines.find("if (clock !== null) {")
        self.assertGreater(guard, -1)
        self.assertGreater(lines.find('createElement("time")'), guard)
        # With no time element the text still sits in the text column.
        rule = re.search(r"^\.log__text\s*\{([^}]*)\}", next_text("components.css"), re.MULTILINE)
        assert rule is not None
        self.assertIn("grid-column: 2", rule.group(1))

    def test_shell_freshness_shares_the_pane_duration(self):
        app = next_text("app.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', app)
        self.assertTrue(imports, "app.js imports from ./agent.js")
        self.assertIn("formatSpan", " ".join(imports))
        self.assertIsNone(re.search(r"function formatAge\(", app))
        self.assertIn("formatSpan(state.ageS)", app)


class NextAgentFixtureContract(NextAgentCase):
    def test_fixture_peek_answers_the_pane_ticket(self):
        server = self.start_fixture_server()
        status, _, body = self.fetch(server, "GET", "/v1/peek?repo=repo-a&number=41")
        self.assertEqual(status, 200)
        peek = json.loads(body)["peek"]
        self.assertEqual(peek["state"], "ready")
        texts = [row["text"] for row in peek["lines"]]
        self.assertIn("Tests pass. Opening the PR.", texts)
        self.assertTrue(any("Running the suite" in text for text in texts))

    def test_fixture_peek_miss_is_not_available_never_404(self):
        server = self.start_fixture_server()
        status, _, body = self.fetch(server, "GET", "/v1/peek?repo=repo-a&number=999")
        self.assertEqual(status, 200)
        peek = json.loads(body)["peek"]
        self.assertEqual(peek["state"], "not-available")
        self.assertEqual(peek["lines"], [])

    def test_snapshot_carries_every_field_the_pane_reads(self):
        server = self.start_fixture_server()
        status, _, body = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)
        doc = json.loads(body)
        rows = {row["id"]: row for row in doc["agents"]}
        row = rows["agent-a9"]
        for field in (
            "repo",
            "number",
            "role",
            "model",
            "runtime",
            "profile",
            "project",
            "doing",
            "state",
            "status",
            "started_at",
            "last_seen",
            "title",
        ):
            self.assertIn(field, row, field)
        self.assertEqual((row["repo"], row["number"]), ("repo-a", 41))
        stages = {(t["repo"], t["number"]): t for t in doc["tickets"]}
        self.assertEqual(stages[("repo-a", 41)]["stage"], "working")
        self.assertEqual(stages[("repo-a", 41)]["round"], 1)

    def test_peek_cadence_is_three_seconds(self):
        api = resources.files("korapy").joinpath("web/api.js").read_text(encoding="utf-8")
        self.assertIn("export const PEEK_POLL_MS = 3000;", api)
