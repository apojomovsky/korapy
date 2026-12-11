"""T8: the Home view at /next#/ (verdict, needs you, running now).

The home screen renders the server's verdict sentence, the needs-you
list, the running agents, the per-project pipeline and the tightest
limit of each kind, all dated from the snapshot's own `now`.

Offline: a real HTTP server on a loopback ephemeral port, spoken to
with `http.client`, plus source reads over the packaged
`korapy/web/next/home.js` and the fixture. No `gh`, no network beyond
loopback, no real state dirs.
"""

import hashlib
import http.client
import json
import math
import pathlib
import re
import threading
import unittest
from importlib import resources

from korapy import dashboard, needsyou, serve, tickets, webui
from tests.test_web_next import STYLE_ATTR, js_body

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)

HOME_SECTIONS = (
    "agents",
    "tickets",
    "needs_you",
    "quota",
    "github",
    "capacity",
    "resources",
    "disk",
    "drive",
    "plan",
    "holds",
    "attention",
)

RETIRED_WORDS = ["stale", "stalled", "active", "live", "unheld", "confirmed", "claimed"]
EXTRA_STATUSES = ["you", "ok", "warn"]


def home_bytes():
    return resources.files("korapy").joinpath("web/next/home.js").read_bytes()


def fixture_doc():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


class HomeCase(unittest.TestCase):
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


class HomeAssetTable(unittest.TestCase):
    def test_home_script_is_in_the_table(self):
        assets = webui.load_assets()
        self.assertIn("/ui/next/home.js", assets)
        self.assertTrue(assets["/ui/next/home.js"].data)

    def test_home_content_type_and_etag(self):
        assets = webui.load_assets()
        asset = assets["/ui/next/home.js"]
        self.assertEqual(asset.content_type, "text/javascript; charset=utf-8")
        want = '"' + hashlib.sha256(asset.data).hexdigest()[:32] + '"'
        self.assertEqual(asset.etag, want)

    def test_every_expected_file_loads_non_empty_utf8(self):
        assets = webui.load_assets()
        for path, asset in assets.items():
            self.assertTrue(asset.data, path)
            asset.data.decode("utf-8")


class HomeDocumentServing(HomeCase):
    def trivial_doc(self):
        return {"schema_version": 1}

    def test_home_script_serves_with_security_headers(self):
        server = self.start_server(self.trivial_doc)
        status, headers, body = self.fetch(server, "GET", "/ui/next/home.js")
        self.assertEqual(status, 200)
        self.assertEqual(body, home_bytes())
        self.assertEqual(headers.get("Content-Type"), "text/javascript; charset=utf-8")
        self.assertEqual(headers.get("Content-Security-Policy"), CSP)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Cache-Control"), "no-cache")
        self.assertIn("ETag", headers)

    def test_conditional_get_yields_304_with_empty_body(self):
        server = self.start_server(self.trivial_doc)
        _, headers, _ = self.fetch(server, "GET", "/ui/next/home.js")
        status, _, body = self.fetch(
            server, "GET", "/ui/next/home.js", headers={"If-None-Match": headers["ETag"]}
        )
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_non_get_on_home_script_is_405(self):
        server = self.start_server(self.trivial_doc)
        status, _, body = self.fetch(server, "POST", "/ui/next/home.js")
        self.assertEqual(status, 405)
        self.assertIn("error", json.loads(body))

    def test_empty_asset_table_is_500_on_home_script(self):
        from contextlib import redirect_stderr
        import io

        server = self.start_server(self.trivial_doc, web_files={})
        err = io.StringIO()
        with redirect_stderr(err):
            status, _, body = self.fetch(server, "GET", "/ui/next/home.js")
            self.assertEqual(status, 500)
            self.assertEqual(json.loads(body), {"error": serve.UI_UNAVAILABLE})

    def test_fixture_server_serves_home_script(self):
        server = self.start_server(serve.fixture_build(str(FIXTURE)))
        status, _, body = self.fetch(server, "GET", "/ui/next/home.js")
        self.assertEqual(status, 200)
        self.assertTrue(body)


class HomeSourceDiscipline(unittest.TestCase):
    def text(self):
        return home_bytes().decode("utf-8")

    def test_no_dangerous_sinks_or_external_references(self):
        text = self.text().replace('"http://www.w3.org/2000/svg"', "")
        self.assertNotIn("innerHTML", text)
        self.assertNotIn("eval(", text)
        self.assertNotIn("document.write", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)

    def test_svg_namespace_has_one_site(self):
        text = self.text()
        self.assertEqual(text.count('"http://www.w3.org/2000/svg"'), 1)

    def test_snapshot_now_is_the_only_clock(self):
        text = self.text()
        self.assertNotIn("Date.now()", text)
        self.assertIn("fleet_header", text)

    def test_no_inline_style_vector(self):
        text = self.text()
        self.assertNotIn(".style", text)
        # The shared STYLE_ATTR resolver: a plain "style=" substring
        # misses `style =` and `STYLE=` variants the next guard trips
        # on, so this guard routes through the same fact.
        self.assertIsNone(STYLE_ATTR.search(text), "no inline style attribute in home.js")
        self.assertIsNone(re.search(r"\son\w+\s*=", text))

    def test_style_guard_catches_whitespace_and_case_variants(self):
        # Ticket 2022 (review low from #1902): the failing scenario is
        # a later edit adding `<div STYLE = "x">` to home.js while this
        # guard stays green. Each variant must trip the shared guard on
        # this file's own text.
        text = self.text()
        for probe in ('<div style = "x">', "<div STYLE=x>", '<div STYLE = "x">'):
            with self.subTest(probe=probe):
                self.assertIsNotNone(STYLE_ATTR.search(text + probe), probe)

    def test_only_the_theme_preference_touches_storage(self):
        text = self.text()
        found = set(re.findall(r"korapy\.[A-Za-z_]+", text))
        self.assertEqual(found, set())

    def test_words_come_from_the_word_table(self):
        text = self.text()
        self.assertIn("STAGES", text)
        # Agent words reach Home through the shared server-word reader,
        # which itself reads no snapshot fact: one owner, no per-view
        # copies and no client-side classifier.
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', text)
        self.assertTrue(any("rowStatus" in chunk for chunk in imports))
        self.assertNotIn("agentStatus", text)
        # Server state reads (row.state/row.derived) are the snapshot's
        # own vocabulary, never shown words; strip them before asserting
        # the retired UI words stay out of the view.
        shown = re.sub(r"\.(state|derived)\s*!?={2,3}\s*\"[^\"]*\"", "", text)
        shown = re.sub(r"\"[^\"]*\"\s*!?={2,3}\s*\w+\.(state|derived)", "", shown)
        for word in RETIRED_WORDS:
            self.assertNotIn('"' + word + '"', shown, word)

    def test_status_words_stay_inside_the_vocabulary(self):
        text = self.text()
        literals = re.findall(r'setAttribute\("data-status",\s*"([a-z]+)"\)', text)
        self.assertTrue(literals, "home pins its status literals for this test")
        for status in literals:
            self.assertIn(status, list(dashboard.STATUSES) + EXTRA_STATUSES + ["held"], status)

    def test_home_reaches_data_as_text_nodes_only(self):
        text = self.text()
        self.assertIn("textContent", text)
        self.assertIn("createElement", text)

    def test_home_imports_the_shared_helpers(self):
        text = self.text()
        self.assertIn("isErrorSection", text)
        self.assertIn("stampAgo", text)
        self.assertNotIn("formatAge", text)
        # Durations read through the pane words, never the fmt.js
        # duration: one duration resolver in the home view.
        self.assertNotIn("formatDuration", text)
        agent = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', text)
        self.assertTrue(any("formatSpan" in chunk for chunk in agent))
        self.assertIn("export function renderHome(", text)

    def test_home_ages_share_the_pane_wording(self):
        text = self.text()
        fmt = resources.files("korapy").joinpath("web/fmt.js").read_bytes().decode("utf-8")
        self.assertNotIn("formatAge", fmt)
        self.assertNotIn("formatAge", text)
        # The retired fmt.js duration is gone too: its "just now" and
        # "5s" words were the second resolver beside the pane words.
        self.assertNotIn("formatDuration", fmt)
        # No second duration resolver lives in the home view: the
        # quiet spans and the running-for column read through the
        # pane's formatSpan instead of keeping a local copy.
        self.assertIsNone(re.search(r"function formatSpan\(", text))
        agent = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', text)
        self.assertTrue(any("stampAgo" in chunk for chunk in agent))
        self.assertTrue(any("formatSpan" in chunk for chunk in agent))
        self.assertIn("formatSpan(idle)", js_body(text, "function statusText("))
        # A non-finite idle never reaches the span: the status line
        # stays bare "quiet" while the sub-line explains, so the two
        # never disagree on the same row.
        self.assertIn("Number.isFinite", js_body(text, "function statusText("))
        doing = js_body(text, "function doingSub(")
        self.assertIn("formatSpan(row.idle_s)", doing)
        self.assertIn("stampAgo(seenMs, nowMs)", doing)

    def test_home_running_for_column_shares_the_pane_wording(self):
        text = self.text()
        # The running-for column is a duration, never an age: it
        # reads through the pane's formatSpan, with the miss wording
        # when either stamp is missing.
        body = js_body(text, "function runningFor(")
        self.assertIn("formatSpan(", body)
        self.assertIn('"not reported"', body)
        self.assertNotIn('" ago"', body)
        # The miss path never stringifies a stamp: a missing header
        # now must read "not reported", never raw epoch millis the
        # way the retired fmt.js duration did with a null nowMs.
        self.assertIn("Number.isFinite(startMs)", body)
        self.assertIn("Number.isFinite(nowMs)", body)
        self.assertNotIn("String(", body)
        section = js_body(text, "function runningSection(")
        self.assertIn("runningFor(parseEpoch(row.started_at), nowMs)", section)
        self.assertNotIn("formatDuration(", section)

    def test_loop_chip_shares_the_pane_wording(self):
        text = self.text()
        body = js_body(text, "function loopChip(")
        # The loop chip names a wait in pane words, never a private
        # minute computation: Math.round(90 / 60) reads "2 min" next to
        # the pane's "1 min" for the same wait.
        self.assertIn("formatSpan(", body)
        self.assertNotIn("Math.round", body)
        self.assertNotIn("Math.max", body)
        self.assertNotIn('" min"', body)
        # An overdue or zero wait never reads "0 s": the chip names
        # the due-now word the countdown sibling uses for past
        # targets, and only finite waits reach the span at all.
        self.assertIn("Number.isFinite", body)
        self.assertIn("<= 0", body)
        self.assertIn("next pass due now", body)

    def test_in_page_anchors_stay_on_home(self):
        shell = resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")
        for anchor in ("#needs", "#running", "#ended"):
            self.assertIn('"' + anchor + '"', shell)
        self.assertIn("renderHome", shell)
        self.assertIn("refreshHomeView", shell)

    def test_home_route_render_restores_the_focused_link(self):
        shell = resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")
        # Both the route render and the poll refresh rebuild the view,
        # so both restore focus to the link that had it.
        self.assertEqual(shell.count("restoreHomeFocus(holder, key);"), 2)
        self.assertIn("homeFocusKey", shell)

    def test_word_table_kinds_match_the_server_kinds(self):
        words = resources.files("korapy").joinpath("web/next/words.js").read_bytes().decode("utf-8")
        match = re.search(r"NEEDS_YOU_KINDS\s*=\s*\{(.*?)\};", words, re.S)
        self.assertIsNotNone(match, "NEEDS_YOU_KINDS")
        assert match is not None
        keys = re.findall(r'"([^"]+)"\s*:', match.group(1))
        # The kinds are the server's vocabulary, not a copy of it: a new
        # server kind fails here until the word table learns its meaning.
        self.assertEqual(keys, list(needsyou.KINDS))

    def test_unknown_needs_you_kinds_render_under_their_raw_text(self):
        text = self.text()
        # No gating on the word table: any non-empty string kind renders.
        self.assertNotIn("NEEDS_YOU_KINDS", text)
        self.assertIn('typeof item.kind === "string"', text)

    def test_home_sections_match_the_view_sections(self):
        text = self.text()
        match = re.search(r"HOME_SECTIONS\s*=\s*\[(.*?)\];", text, re.S)
        self.assertIsNotNone(match, "HOME_SECTIONS")
        assert match is not None
        names = re.findall(r'"([^"]+)"', match.group(1))
        # The sections are the view's own vocabulary, not a copy of it:
        # a new home.js section fails here until the error-branch tuple
        # learns it, so problemNotices() never gains an uncovered body.
        self.assertEqual(names, list(HOME_SECTIONS))

    def test_agents_list_uses_plain_list_roles(self):
        text = self.text()
        self.assertIn('setAttribute("role", "list")', text)
        self.assertIn('setAttribute("role", "listitem")', text)
        self.assertNotIn("listbox", text)
        self.assertNotIn('"option"', text)

    def test_agent_links_name_the_agent(self):
        text = self.text()
        self.assertIn('"Open agent " + id', text)

    def test_agent_rows_link_to_the_agent_pane(self):
        text = self.text()
        # Selecting a row opens the agent pane route: the stage
        # filtering later ticket must not lose this target.
        self.assertIn('"#/a/" + encodeURIComponent(id)', text)

    def test_pipeline_tiles_link_to_the_filtered_tickets_view(self):
        text = self.text()
        # Each cell links to the Tickets view filtered to that stage:
        # the later Tickets ticket filters on both parameters.
        self.assertIn(
            '"#/tickets?project=" + encodeURIComponent(project)'
            ' + "&stage=" + encodeURIComponent(stage)',
            text,
        )

    def test_needs_you_kind_titles_are_pinned(self):
        words = resources.files("korapy").joinpath("web/next/words.js").read_bytes().decode("utf-8")
        match = re.search(r"NEEDS_YOU_KINDS\s*=\s*\{(.*?)\};", words, re.S)
        self.assertIsNotNone(match, "NEEDS_YOU_KINDS")
        assert match is not None
        keys = re.findall(r'"([^"]+)"\s*:', match.group(1))
        self.assertEqual(keys, list(needsyou.KINDS))

        def kind_title(kind):
            titled = []
            for index, part in enumerate(kind.split("-")):
                if part == "ci":
                    titled.append("CI")
                elif index == 0:
                    titled.append(part[:1].upper() + part[1:])
                else:
                    titled.append(part)
            return " ".join(titled)

        # Every rendered kind title is pinned: a reworded helper or a
        # new kind silently breaks the words-only criterion otherwise.
        self.assertEqual(
            {key: kind_title(key) for key in keys},
            {
                "decision": "Decision",
                "agent-lost": "Agent lost",
                "agent-failed": "Agent failed",
                "stuck": "Stuck",
                "ci-failed": "CI failed",
                "limit-blocked": "Limit blocked",
                "doctor": "Doctor",
            },
        )
        text = self.text()
        self.assertIn("kindTitle(item.kind)", text)
        body = js_body(text, "function kindTitle(")
        self.assertIn('"ci"', body)
        self.assertIn('"CI"', body)
        self.assertIn("charAt(0).toUpperCase()", body)
        # The shape, not just the words: capitalizing every part or
        # changing the separator keeps every substring above while
        # changing each rendered title, so the guard, the single
        # uppercasing and the separator are pinned too.
        self.assertIn("if (index === 0)", body)
        self.assertEqual(body.count("toUpperCase()"), 1)
        self.assertIn('.split("-")', body)
        self.assertIn("part.slice(1)", body)
        self.assertIn('.join(" ")', body)

    def test_tile_note_words_are_pinned(self):
        text = self.text()
        body = js_body(text, "function tileNote(")
        literals = re.findall(r'return\s+"([^"]*)"', body)
        # Every invented note word is pinned here: a new word or a
        # reworded one fails instead of slipping past the suite. The
        # merged age delegates to stampAgo, so it pins no word.
        self.assertEqual(
            sorted(set(literals)),
            sorted(["", "waiting", "by #", "round ", "pull #"]),
        )
        self.assertIn("stampAgo(", body)

    def test_pipeline_stage_names_are_pinned(self):
        words = resources.files("korapy").joinpath("web/next/words.js").read_bytes().decode("utf-8")
        match = re.search(r"STAGES\s*=\s*\[(.*?)\];", words, re.S)
        self.assertIsNotNone(match, "STAGES")
        assert match is not None
        stages = re.findall(r'"([^"]+)"', match.group(1))
        self.assertTrue(stages)

        def stage_name(stage):
            if stage == "merged":
                return "Merged today"
            return stage[:1].upper() + stage[1:]

        # The pipeline head words are pinned per stage: a reworded
        # stage name breaks the words-only criterion otherwise.
        self.assertEqual(
            [stage_name(stage) for stage in stages],
            ["Queued", "Blocked", "Working", "In review", "Fixing", "Shipping", "Merged today"],
        )
        text = self.text()
        body = js_body(text, "function stageName(")
        self.assertIn('"Merged today"', body)
        # The shape, not just the merged word: only the first letter
        # is uppercased, so "In review" never becomes "In Review".
        self.assertIn('stage === "merged"', body)
        self.assertEqual(body.count("toUpperCase()"), 1)
        self.assertIn("stage.slice(1)", body)
        # One fact, one place: the Tickets view labels the same
        # stages with the same words as the Home tiles, so the
        # second resolver is pinned to the same list.
        shell = resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")
        labels_match = re.search(r"STAGE_LABELS\s*=\s*\{(.*?)\};", shell, re.S)
        self.assertIsNotNone(labels_match, "STAGE_LABELS")
        assert labels_match is not None
        labels = re.findall(r'"?([\w][\w ]*)"?\s*:\s*"([^"]+)"', labels_match.group(1))
        self.assertEqual([key for key, _ in labels], stages)
        self.assertEqual([label for _, label in labels], [stage_name(stage) for stage in stages])

    def test_ended_count_is_text_not_a_link(self):
        text = self.text()
        body = js_body(text, "function runningSection(")
        # The folded ended line is text, never a link: no ended
        # section exists, so a self-anchor lands back on itself.
        self.assertNotIn('"#ended"', body)
        self.assertIn("ended today", body)
        self.assertIn('setAttribute("id", "ended")', body)

    def test_pipeline_counts_come_from_the_pipeline_section(self):
        text = self.text()
        # The server computes the counts once; the tiles read the
        # per-project counts from the pipeline section instead of
        # counting ticket rows. The rows only feed the tile notes.
        body = js_body(text, "function pipelineSection(")
        self.assertIn('sectionOk(doc, "pipeline")', body)
        self.assertIn("by_project", body)
        self.assertIn("tileNote(stage, cell, nowMs)", body)

    def test_pipeline_section_never_counts_ticket_rows(self):
        text = self.text()
        # One fact, one place: without the pipeline section the pane
        # reads no counts, like the terminal, instead of counting the
        # ticket rows itself.
        body = js_body(text, "function pipelineSection(")
        self.assertNotIn("cell.length", body)
        self.assertIn("Pipeline counts not reported.", body)

    def test_status_word_comes_from_the_server(self):
        agent = resources.files("korapy").joinpath("web/next/agent.js").read_bytes().decode("utf-8")
        shell = resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")
        # No view derives the word: no classifier, no quiet bound and
        # no fallback constant anywhere in the client.
        for text, name in ((agent, "agent.js"), (self.text(), "home.js"), (shell, "app.js")):
            self.assertNotIn("agentStatus", text, name)
            self.assertNotIn("quietBound", text, name)
            self.assertNotIn("QUIET_AFTER_S", text, name)

    def test_status_reader_has_a_single_shared_owner(self):
        agent = resources.files("korapy").joinpath("web/next/agent.js").read_bytes().decode("utf-8")
        shell = resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")
        home = self.text()
        # The reader lives once, in the agent pane module; Home and
        # the shell import it instead of keying the server word
        # themselves, so a new word can never split the views.
        self.assertIn("export function rowStatus(", agent)
        for text, name in ((home, "home.js"), (shell, "app.js")):
            self.assertIsNone(re.search(r"function rowStatus\(", text), name)
            imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', text)
            self.assertTrue(any("rowStatus" in chunk for chunk in imports), name)
        # The one reader passes the server word through untouched.
        body = js_body(agent, "export function rowStatus(")
        self.assertIn("row.status", body)


def js_format_span(total_s):
    """The `formatSpan` twin in `next/agent.js`, transliterated.

    Bools are never numbers and only finite numbers pass, exactly like
    the shipped body. `test_home_ages_share_the_pane_wording`,
    `test_home_running_for_column_shares_the_pane_wording` and
    `test_loop_chip_shares_the_pane_wording` fail on any rewording
    of the shipped bodies, which is the signal to update this mirror
    and re-check the matrix below.
    """
    if isinstance(total_s, bool) or not isinstance(total_s, (int, float)):
        return "not reported"
    if not math.isfinite(total_s):
        return "not reported"
    secs = max(0, math.floor(total_s))
    if secs < 60:
        return str(secs) + " s"
    mins = secs // 60
    if mins < 60:
        return str(mins) + " min"
    hours = mins // 60
    if hours < 48:
        rest = mins - hours * 60
        return str(hours) + " h" if rest == 0 else str(hours) + " h " + str(rest) + " m"
    return str(hours // 24) + " d"


def js_loop_chip_text(next_pass_in_s):
    """The `loopChip` wait branch in `next/home.js`, transliterated.

    Only finite waits reach the span, exactly like the shipped body:
    a wait at or past zero reads the due-now word, anything else is
    no chip. `test_loop_chip_wait_words` fails on any edit to the
    shipped branch, which is the signal to update this mirror and
    re-check the matrix below.
    """
    if isinstance(next_pass_in_s, bool) or not isinstance(next_pass_in_s, (int, float)):
        return None
    if not math.isfinite(next_pass_in_s):
        return None
    if next_pass_in_s <= 0:
        return "Loop running, next pass due now"
    return "Loop running, next pass in " + js_format_span(next_pass_in_s)


class HomePaneSpanAgreement(unittest.TestCase):
    """Home spans read the pane's words: one shared resolver.

    The quiet line, the running-for column and the loop chip all read
    through the pane's `formatSpan`, so the matrix below pins the
    ticket's own divergence examples in pane words: a 90 s idle reads
    "1 min" (the retired local copy read "2 min") and a 2 s-old start
    reads "2 s" (the retired fmt.js duration read "just now").
    """

    MATRIX = (
        (2, "2 s"),
        (30, "30 s"),
        (90, "1 min"),
        (3600, "1 h"),
        (3900, "1 h 5 m"),
        (7200, "2 h"),
        # Boundaries the shipped branches turn on: the minute break,
        # the hour break, and the 48 h day break, plus the miss
        # wordings for non-countable and non-finite inputs.
        (0, "0 s"),
        (-5, "0 s"),
        (59, "59 s"),
        (60, "1 min"),
        (169200, "47 h"),
        (172800, "2 d"),
        (float("inf"), "not reported"),
        (float("nan"), "not reported"),
        (True, "not reported"),
        ("90", "not reported"),
    )

    def test_ticket_scenarios_read_pane_words(self):
        for seconds, words in self.MATRIX:
            self.assertEqual(js_format_span(seconds), words, seconds)

    def test_format_span_body_keeps_the_pane_words(self):
        agent = resources.files("korapy").joinpath("web/next/agent.js").read_text(encoding="utf-8")
        body = js_body(agent, "export function formatSpan(")
        # The matrix above pins the mirror: this pins the shipped
        # body it mirrors, so a rewording of the span (or a dropped
        # branch) fails here instead of passing green beside a split
        # Home and pane.
        for token in (
            '" s"',
            '" min"',
            '" h "',
            '" m"',
            '" d"',
            '"not reported"',
            "Math.floor",
            "Math.max",
        ):
            self.assertIn(token, body, token)
        # Boundary-aware: a bare "48" stays green when the day break
        # is raised (e.g. `hours < 480`), so pin the comparison itself.
        self.assertRegex(body, r"hours\s*<\s*48\b", "hours < 48")

    def test_loop_chip_wait_words(self):
        for seconds, words in (
            (3900, "Loop running, next pass in 1 h 5 m"),
            (60, "Loop running, next pass in 1 min"),
            (1, "Loop running, next pass in 1 s"),
            (0, "Loop running, next pass due now"),
            (-30, "Loop running, next pass due now"),
            (float("inf"), None),
            (float("nan"), None),
            (True, None),
            ("90", None),
            (None, None),
        ):
            self.assertEqual(js_loop_chip_text(seconds), words, seconds)


class HomeContract(unittest.TestCase):
    """Every field the Home view reads exists over the fixture."""

    def setUp(self):
        self.doc = fixture_doc()

    def test_verdict_sentence_is_always_present(self):
        verdict = self.doc["needs_you"]["verdict"]
        self.assertIsInstance(verdict["sentence"], str)
        self.assertTrue(verdict["sentence"])
        for key in ("needs_you", "running", "waiting", "held"):
            self.assertIsInstance(verdict[key], int)

    def test_every_needs_you_item_has_what_why_what_to_do_age_and_link(self):
        items = self.doc["needs_you"]["items"]
        self.assertTrue(items)
        for item in items:
            self.assertIn(item["kind"], needsyou.KINDS)
            for key in ("ref", "title", "why", "do", "link"):
                self.assertIsInstance(item[key], str, (item, key))
                self.assertTrue(item[key], (item, key))
            since = item["since"]
            self.assertTrue(since is None or isinstance(since, (int, float)), item)

    def test_every_non_ended_agent_has_status_ticket_role_activity_time_and_model(self):
        rows = [row for row in self.doc["agents"] if row["state"] != "finished"]
        self.assertTrue(rows)
        for row in rows:
            for key in ("id", "state", "doing", "role", "model", "title"):
                self.assertIn(key, row, row)
            self.assertIsInstance(row["state"], str)
            self.assertTrue(
                row["started_at"] is None or isinstance(row["started_at"], (int, float))
            )
            self.assertTrue(row["last_seen"] is None or isinstance(row["last_seen"], (int, float)))

    def test_ended_agents_fold_into_one_line(self):
        ended = [row for row in self.doc["agents"] if row["state"] == "finished"]
        self.assertTrue(ended)

    def test_every_project_lane_has_counts_per_stage(self):
        rows = self.doc["tickets"]
        self.assertTrue(rows)
        projects = {row["project"] for row in rows}
        self.assertTrue(len(projects) >= 1)
        for row in rows:
            self.assertIn(row["stage"], tickets.STAGES, row)
            self.assertIsInstance(row["project"], str)
            self.assertIsInstance(row["repo"], str)
            self.assertIsInstance(row["number"], int)

    def test_limits_inputs_have_the_tightest_of_each_kind(self):
        providers = self.doc["quota"]["providers"]
        self.assertTrue(providers)
        for provider in providers.values():
            for window in provider["windows"].values():
                self.assertIsInstance(window["used_pct"], (int, float))
        buckets = self.doc["github"]["buckets"]
        self.assertTrue(buckets)
        for bucket in buckets.values():
            self.assertIsInstance(bucket["remaining"], int)
            self.assertIsInstance(bucket["limit"], int)
        self.assertIsInstance(self.doc["capacity"]["total_cap"], int)
        self.assertIsInstance(self.doc["capacity"]["live"], int)
        self.assertTrue(self.doc["disk"]["paths"])
        for path in self.doc["disk"]["paths"]:
            for key in ("path", "total", "free"):
                self.assertIn(key, path)


class HomeVariants(unittest.TestCase):
    """Fixture variants: empty needs-you, error sections, a past now."""

    def test_empty_needs_you_keeps_the_all_clear_sentence(self):
        doc = fixture_doc()
        doc["needs_you"] = {
            "items": [],
            "verdict": {
                "needs_you": 0,
                "running": 2,
                "waiting": 0,
                "held": 0,
                "sentence": "Nothing needs you (2 running, 0 waiting, 0 held).",
            },
        }
        self.assertEqual(doc["needs_you"]["items"], [])
        self.assertTrue(doc["needs_you"]["verdict"]["sentence"].startswith("Nothing needs you"))
        text = home_bytes().decode("utf-8")
        self.assertIn("all-clear", text)
        self.assertIn("Nothing needs you", text)

    def test_error_sections_render_a_data_problem_line_outside_needs_you(self):
        doc = fixture_doc()
        doc["attention"] = {"error": "attention section failed"}
        doc["quota"] = {"error": "quota section failed"}
        doc["holds"] = {"error": "holds section failed"}
        for section in ("attention", "quota", "holds"):
            body = doc[section]
            self.assertEqual(set(body), {"error"})
        text = home_bytes().decode("utf-8")
        self.assertIn("notice", text)
        self.assertIn("isErrorSection", text)
        self.assertIn("data problem", text.lower())
        self.assertIn("for (const name of HOME_SECTIONS)", text)
        for section in HOME_SECTIONS:
            self.assertIn('"' + section + '"', text, section)

    def test_ages_come_from_the_snapshot_now(self):
        doc = fixture_doc()
        old_now = doc["fleet_header"]["now"]
        pinned_base = 1700000000.0
        shift = pinned_base - old_now
        # The header now is set after the walk: every other epoch-like
        # number keeps its relative age, plus one extra hour, so no
        # genuine sub-minute age survives the pin.
        del doc["fleet_header"]["now"]
        stamps = []

        def shift_stamps(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if (
                        isinstance(item, (int, float))
                        and not isinstance(item, bool)
                        and abs(item - old_now) < 5 * 365 * 86400
                    ):
                        value[key] = item + shift
                        stamps.append(value[key])
                    else:
                        shift_stamps(item)
            elif isinstance(value, list):
                for item in value:
                    shift_stamps(item)

        shift_stamps(doc)
        pinned_now = pinned_base - 3600.0
        doc["fleet_header"]["now"] = pinned_now
        self.assertTrue(stamps)
        for stamp in stamps:
            self.assertGreater(abs(pinned_now - stamp), 60)
        text = home_bytes().decode("utf-8")
        self.assertNotIn("Date.now()", text)
        self.assertNotIn("just now", text)


class SnapshotPollCaching(unittest.TestCase):
    """The shell poll reuses its snapshot: ETag, 304, warming."""

    def shell(self):
        return resources.files("korapy").joinpath("web/next/app.js").read_bytes().decode("utf-8")

    def test_poll_sends_if_none_match_and_keeps_its_doc_on_304(self):
        shell = self.shell()
        self.assertIn("If-None-Match", shell)
        # Boundary-aware: a bare "304" stays green beside e.g.
        # `res.status === 3040`, so pin the comparison itself.
        self.assertRegex(shell, r"status\s*===\s*304\b", "res.status === 304")

    def test_warming_never_marks_the_shell_offline(self):
        shell = self.shell()
        self.assertIn("warming", shell)

    def test_home_refresh_is_keyed_on_the_minute(self):
        shell = self.shell()
        body = js_body(shell, "function refreshHomeView()")
        # Ages render from the snapshot now while the print strips it:
        # without the minute bucket an idle fleet freezes its ages.
        self.assertIn("homeKey()", body)
        self.assertIn("homePrint", body)
        keyed = js_body(shell, "function homeKey()")
        self.assertIn("fingerprint(state.doc)", keyed)
        self.assertIn("snapshotNowS", keyed)
        self.assertIn("Math.floor", keyed)
        self.assertIn("/ 60", keyed)


if __name__ == "__main__":
    unittest.main()
