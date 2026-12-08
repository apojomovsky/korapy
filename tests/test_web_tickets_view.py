"""T10: the tickets view with stages and why-stuck detail (host mode).

The Tickets view (`#/tickets`, `?project=` filter) renders one swim
lane per project with seven stage columns from the snapshot's
`tickets` section, cards carrying the overlay (agent status, round,
blocked by, waiting, held, time in stage), and a ticket detail
(`#/t/<repo>/<n>`, `#/t/<n>`) answering why the ticket waits from the
row's `wait` and stage, with facts and a journal timeline from
`/v1/activity`. The focus band stays hidden until a `focus` section
exists.

Offline: a real HTTP server on a loopback ephemeral port serves the
committed fixture (`fixture_build` plus `fixture_activity`); source
reads cover the packaged `korapy/web/next/` files. No `gh`, no
network beyond loopback, no real state dirs.

Source-string pins stand in for rendered behavior until the
DOM-level harness lands (tracked follow-up #1480): a pinned string
still passes with the wiring deleted, so string presence is never
proof the view renders it.
"""

import http.client
import json
import re
import threading
import unittest
from importlib import resources
from pathlib import Path

from korapy import serve
from tests.test_web_next import STYLE_ATTR

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"


def next_text(name):
    return resources.files("korapy").joinpath(f"web/next/{name}").read_text(encoding="utf-8")


def fixture_doc():
    with open(FIXTURE, encoding="utf-8") as handle:
        return json.load(handle)


class TicketsLoopback(unittest.TestCase):
    def start_server(self):
        return self.start_server_with(None)

    def start_server_with(self, doc):
        server = serve.make_server(
            build=(lambda: doc) if doc is not None else serve.fixture_build(str(FIXTURE)),
            activity_fixture=serve.fixture_activity(str(FIXTURE)),
            quiet=True,
        )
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

    def fetch(self, server, target):
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", target)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()


class TicketsContract(TicketsLoopback):
    """Every field the tickets view reads, served with its type."""

    def test_snapshot_serves_the_ticket_rows_the_view_reads(self):
        server = self.start_server()
        status, doc = self.fetch(server, "/v1/snapshot")
        self.assertEqual(status, 200)
        self.assertIsInstance(doc["tickets"], list)
        self.assertTrue(doc["tickets"])
        for row in doc["tickets"]:
            self.assertIsInstance(row["repo"], str)
            self.assertIsInstance(row["number"], int)
            self.assertIsInstance(row["title"], str)
            self.assertTrue(row["project"] is None or isinstance(row["project"], str))
            self.assertIn(
                row["stage"],
                ("queued", "blocked", "working", "in review", "fixing", "shipping", "merged"),
                row,
            )
            self.assertIsInstance(row["round"], int)
            self.assertIsInstance(row["blocked_by"], list, row)
            self.assertTrue(all(isinstance(ref, str) for ref in row["blocked_by"]), row)
            self.assertTrue(row["pull"] is None or isinstance(row["pull"], int), row)
            self.assertTrue(row["since"] is None or isinstance(row["since"], (int, float)), row)
            self.assertTrue(row["wait"] is None or isinstance(row["wait"], str), row)
            self.assertTrue(
                row["board_status"] is None or isinstance(row["board_status"], str), row
            )
            self.assertIsInstance(row["board_matches"], bool, row)

    def test_agents_carry_the_overlay_fields(self):
        server = self.start_server()
        _, doc = self.fetch(server, "/v1/snapshot")
        self.assertIsInstance(doc["agents"], list)
        for row in doc["agents"]:
            for key in ("repo", "number", "role", "state", "idle_s", "doing"):
                self.assertIn(key, row, row)
            self.assertTrue(
                row["started_at"] is None or isinstance(row["started_at"], (int, float))
            )
            self.assertTrue(row["last_seen"] is None or isinstance(row["last_seen"], (int, float)))

    def test_snapshot_serves_project_modes_for_the_lane_heads(self):
        server = self.start_server()
        _, doc = self.fetch(server, "/v1/snapshot")
        section = doc["projects"]
        self.assertIsInstance(section, list)
        self.assertTrue(section)
        for row in section:
            self.assertIsInstance(row["name"], str, row)
            self.assertIn(row["mode"], ("labels", "board", None), row)

    def test_holds_carry_the_held_overlay(self):
        server = self.start_server()
        _, doc = self.fetch(server, "/v1/snapshot")
        holds = doc["holds"]
        self.assertIsInstance(holds["tickets"], list)
        for held in holds["tickets"]:
            self.assertIsInstance(held["ref"], str)

    def test_snapshot_now_is_a_number_for_stage_ages(self):
        server = self.start_server()
        _, doc = self.fetch(server, "/v1/snapshot")
        header = doc["fleet_header"]
        self.assertTrue(
            isinstance(header.get("now"), (int, float)) or isinstance(header.get("now_iso"), str)
        )

    def test_activity_serves_the_timeline_entries(self):
        server = self.start_server()
        status, doc = self.fetch(server, "/v1/activity?limit=200")
        self.assertEqual(status, 200)
        self.assertIsInstance(doc["entries"], list)
        for entry in doc["entries"]:
            self.assertIsInstance(entry.get("at"), str, entry)
            self.assertIsInstance(entry.get("kind"), str, entry)
            refs = entry.get("refs")
            if refs is not None:
                self.assertTrue(all(isinstance(ref, str) for ref in refs), entry)
            text = entry.get("text", entry.get("evidence", entry.get("ref")))
            self.assertTrue(text is None or isinstance(text, str), entry)

    def test_fixture_covers_every_answer_case(self):
        doc = fixture_doc()
        rows = doc["tickets"]
        self.assertTrue(any(row["wait"] for row in rows), "a waiting row")
        self.assertTrue(
            any(row["stage"] == "blocked" and row["blocked_by"] for row in rows),
            "a blocked row naming its blocker",
        )
        self.assertTrue(any(not row["board_matches"] for row in rows), "a board-drift row")
        self.assertTrue(any(row["stage"] == "merged" for row in rows), "a merged-today row")

    def test_fixture_covers_both_project_modes(self):
        doc = fixture_doc()
        modes = {row["mode"] for row in doc["projects"]}
        self.assertEqual(modes, {"labels", "board"})


class TwoClickTargets(TicketsLoopback):
    """Click one (home needs-you) lands on click two (the detail answer).

    The needs-you links are server-built, so this pins their targets
    against the tickets section: every stuck link names a row the
    detail can open, and every such row names a cause the answer links
    (a blocking ticket, a limit wait, an agent on the ticket, or board
    drift, which links the tickets view where the evidence sits). The
    detail's own cause links (`#/t/`, `#/limits`, `#/a/`, `#/tickets`
    for drift) are pinned by source below; the answer text is drawn
    from the row, so no second link resolver exists to drift.
    """

    def test_ticket_links_name_rows_with_a_linkable_cause(self):
        doc = fixture_doc()
        rows = {(row["repo"], row["number"]): row for row in doc["tickets"]}

        def parses(repo, ref):
            if not isinstance(ref, str) or not ref:
                return False
            if ref.startswith("#"):
                return True
            at = ref.find("#")
            return at > 0 and ref[at + 1 :].isdigit()

        agents = {
            (row.get("repo"), row.get("number"))
            for row in doc["agents"]
            if isinstance(row, dict) and row.get("id")
        }
        ticket_links = [
            item["link"]
            for item in doc["needs_you"]["items"]
            if isinstance(item, dict)
            and item.get("kind") in ("stuck",)
            and str(item.get("link", "")).startswith("#/t/")
        ]
        self.assertTrue(ticket_links, "the fixture links stuck tickets from needs-you")
        for link in ticket_links:
            rest = link[len("#/t/") :]
            if "/" in rest:
                repo, raw = rest.split("/", 1)
            else:
                matches = [key for key in rows if str(key[1]) == rest]
                self.assertEqual(len(matches), 1, f"ambiguous bare link {link}")
                repo, _ = matches[0]
                raw = rest
            row = rows.get((repo, int(raw)))
            self.assertIsNotNone(row, f"needs-you link names no ticket row: {link}")
            assert row is not None
            refs = row["blocked_by"] if isinstance(row.get("blocked_by"), list) else []
            cause = (
                any(parses(repo, ref) for ref in refs)
                or bool(row.get("wait"))
                or (repo, int(raw)) in agents
                or not row["board_matches"]
            )
            self.assertTrue(cause, f"detail for {link} names no linkable cause")


class AmbiguousNumber(TicketsLoopback):
    """`#/t/<n>` with one number in two repos lists both candidates.

    The fixture keeps every number unique, so this serves a variant
    sharing one number across `repo-a` and `repo-b`: the server half
    of the disambiguation branch (both candidates present with the
    fields the detail list links), while source pins each candidate
    link to the full `#/t/<repo>/<n>` ref.
    """

    def test_shared_number_serves_both_candidates(self):
        doc = fixture_doc()
        rows = [dict(row) for row in doc["tickets"]]
        first = next(row for row in rows if row["repo"] == "repo-a")
        second = next(row for row in rows if row["repo"] == "repo-b")
        second["number"] = first["number"]
        server = self.start_server_with(dict(doc, tickets=rows))
        status, served = self.fetch(server, "/v1/snapshot")
        self.assertEqual(status, 200)
        candidates = [row for row in served["tickets"] if row["number"] == first["number"]]
        self.assertEqual({row["repo"] for row in candidates}, {"repo-a", "repo-b"})
        for row in candidates:
            self.assertTrue(row["title"], row)

    def test_candidates_link_to_the_full_ref(self):
        # String presence, not the rendered link; the harness is #1480.
        app = next_text("app.js")
        self.assertIn("ticketHash(row.repo, row.number)", app)
        self.assertIn('linkEl(row.repo + "#" + row.number', app)


class TicketsModuleShape(unittest.TestCase):
    """The tickets module loads: imports resolve and nothing is redeclared.

    The suite cannot execute ES modules, but a module that fails to
    parse renders nothing at all, so these structural reads stand in:
    every name `app.js` imports must be exported by the module file it
    names, and no imported name may also be declared in `app.js`.
    """

    def test_no_imported_name_is_redeclared(self):
        import re

        app = next_text("app.js")
        imported = set()
        for match in re.finditer(r"import\s*\{(.*?)\}\s*from", app, re.S):
            for name in match.group(1).split(","):
                local = name.strip().split(" as ")[-1].strip()
                if local:
                    imported.add(local)
        declared = set(re.findall(r"^(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", app, re.M))
        self.assertEqual(imported & declared, set(), "imported and redeclared")

    def test_imports_resolve_to_module_exports(self):
        import re

        app = next_text("app.js")
        for match in re.finditer(r"import\s*\{(.*?)\}\s*from\s*\"([^\"]+)\"", app, re.S):
            names = [name.strip().split(" as ")[0].strip() for name in match.group(1).split(",")]
            names = [name for name in names if name]
            target = match.group(2)
            if target.startswith("./"):
                source = next_text(target[2:])
            elif target.startswith("../"):
                source = (
                    resources.files("korapy")
                    .joinpath("web/" + target[3:])
                    .read_text(encoding="utf-8")
                )
            else:
                self.fail(f"unexpected import target {target}")
            exported = set(
                re.findall(
                    r"export\s+(?:async\s+function|function|const|let|var)\s+([A-Za-z_$][\w$]*)",
                    source,
                )
            )
            for name in names:
                self.assertIn(name, exported, f"{target} exports no {name}")


class TicketsWords(unittest.TestCase):
    """The view's word table agrees with the server's enums."""

    def test_stuck_thresholds_match_the_tickets_builder(self):
        from korapy import tickets

        text = next_text("words.js")
        import re

        match = re.search(r"STUCK_AFTER_S\s*=\s*\{(.*?)\};", text, re.S)
        self.assertIsNotNone(match, "words.js names the stuck thresholds")
        assert match is not None
        found = dict(re.findall(r'"([^"]+)"\s*:\s*(\d+)', match.group(1)))
        want = dict(tickets.STUCK_AFTER_S.items())
        self.assertEqual({stage: int(found[stage]) for stage in want}, want)

    def test_project_modes_match_the_tracker_variants(self):
        from korapy import trackers

        text = next_text("words.js")
        import re

        match = re.search(r"PROJECT_MODES\s*=\s*\{(.*?)\};", text, re.S)
        self.assertIsNotNone(match, "words.js names the project modes")
        assert match is not None
        found = set(re.findall(r'"([^"]+)"\s*:', match.group(1)))
        self.assertEqual(found, set(trackers.VARIANTS))


class TicketsSource(unittest.TestCase):
    """The tickets renderer draws from the snapshot, in text nodes."""

    def test_tickets_view_renders_lanes_stages_cards_and_detail(self):
        app = next_text("app.js")
        for name in ("renderTickets", "renderTicketDetail", "ticketCards", "whyAnswer"):
            self.assertIn(name, app, name)
        for stage in ("queued", "blocked", "working", "in review", "fixing", "shipping"):
            self.assertIn('"' + stage + '"', app, stage)
        self.assertIn("Merged today", app)
        self.assertIn("STUCK_AFTER_S", app)
        self.assertIn("createElement", app)
        self.assertIn("textContent", app)

    def test_no_forbidden_sinks_in_the_tickets_render(self):
        app = next_text("app.js")
        for sink in ("innerHTML", "eval(", "document.write", ".style", "Date.now()"):
            self.assertNotIn(sink, app, sink)
        # The shared STYLE_ATTR resolver: a plain "style=" substring
        # misses `style =` and `STYLE=` variants the next guard trips
        # on, so this guard routes through the same fact.
        self.assertIsNone(STYLE_ATTR.search(app), "no inline style attribute in app.js")
        self.assertNotIn("outerHTML", app)

    def test_style_guard_catches_whitespace_and_case_variants(self):
        # Ticket 2022 (review low from #1902): the failing scenario is
        # a later edit adding `<div STYLE = "x">` to app.js while this
        # guard stays green. Each variant must trip the shared guard on
        # this file's own text.
        app = next_text("app.js")
        for probe in ('<div style = "x">', "<div STYLE=x>", '<div STYLE = "x">'):
            with self.subTest(probe=probe):
                self.assertIsNotNone(STYLE_ATTR.search(app + probe), probe)

    def test_detail_links_the_cause(self):
        app = next_text("app.js")
        self.assertIn('"#/limits"', app)
        self.assertIn('"#/t/"', app)
        self.assertIn('"#/a/"', app)
        self.assertIn('"#/tickets"', app)

    def test_board_drift_sentence_links_the_evidence(self):
        app = next_text("app.js")
        self.assertIn("Board says ", app)
        self.assertIn("See the evidence.", app)

    def test_bare_number_route_lists_candidates_instead_of_guessing(self):
        app = next_text("app.js")
        self.assertIn("matches more than one", app)
        self.assertIn("candidates", app.lower())

    def test_card_highlight_follows_the_resolved_row(self):
        app = next_text("app.js")
        self.assertIn("resolveTicket(doc, route).row", app)

    def test_unmapped_rows_keep_a_lane(self):
        app = next_text("app.js")
        self.assertIn("[...projects, null]", app)

    def test_lane_heads_show_the_project_mode(self):
        app = next_text("app.js")
        self.assertIn("projectsOf(doc)", app)
        self.assertIn("PROJECT_MODES[mode]", app)
        self.assertIn('" merged today"', app)

    def test_failed_timeline_retries_on_the_next_poll(self):
        # String presence, not the rendered retry; the harness is #1480.
        app = next_text("app.js")
        self.assertIn('state.activity.status === "failed"', app)

    def test_timeline_refetches_while_the_detail_stays_open(self):
        # String presence, not the rendered refetch; the harness is #1480.
        app = next_text("app.js")
        self.assertIn('state.activity.status === "ready"', app)

    def test_timeline_resolve_ignores_a_stale_generation(self):
        app = next_text("app.js")
        self.assertIn("timelineSeq", app)
        self.assertIn("state.activity.seq !== seq", app)

    def test_timeline_generation_comment_names_the_revisit_race(self):
        app = next_text("app.js")
        lines = app.splitlines()
        anchor = next(index for index, line in enumerate(lines) if line == "let timelineSeq = 0;")
        start = anchor
        while start > 0:
            stripped = lines[start - 1].strip()
            if stripped != "" and not stripped.startswith("//"):
                break
            start -= 1
        comment = "\n".join(lines[start:anchor])
        self.assertIn("revisit", comment)
        self.assertNotIn("polls reset", comment)

    def test_source_pins_point_at_the_dom_harness_follow_up(self):
        # The needle is built, never written, so this body holds no
        # literal of its own: deleting every real pointer must fail.
        needle = "#" + "1480"
        own = Path(__file__).read_text(encoding="utf-8")
        docstring = own.split('"""', 2)[1]
        self.assertIn(needle, docstring, "module docstring names the harness follow-up")
        for name in (
            "test_candidates_link_to_the_full_ref",
            "test_failed_timeline_retries_on_the_next_poll",
            "test_timeline_refetches_while_the_detail_stays_open",
        ):
            marker = "def " + name + "("
            self.assertIn(marker, own, name)
            start = own.index(marker)
            tail = own[start:]
            end = tail.find("\n    def ", 1)
            if end == -1:
                end = len(tail)
            self.assertIn(needle, tail[:end], name)

    def test_unknown_stages_keep_a_visible_notice(self):
        app = next_text("app.js")
        self.assertIn("!STAGES.includes(row.stage)", app)
        self.assertIn("in an unexpected stage: ", app)

    def test_agent_sentence_names_the_role(self):
        app = next_text("app.js")
        self.assertIn("agent.role === WORKER_ROLE", app)
        self.assertIn('agentNoun(agent, true) + " " + agent.id + " is on this ticket. "', app)
        self.assertIn('agentNoun(agent, false) + " " + agent.id', app)

    def test_agent_role_words_match_the_server_roles(self):
        # The ticket views read the snapshot's role wire strings
        # through named constants, never their own literals: a rename
        # of reviewrecord.REVIEWER_ROLE fails here instead of silently
        # resolving a reviewer-only ticket to a reviewer row. String
        # presence, not the rendered fallback; the harness is #1480.
        from korapy import prompts, reviewrecord

        app = next_text("app.js")
        worker = re.search(r'const WORKER_ROLE = "([^"]+)";', app)
        reviewer = re.search(r'const REVIEWER_ROLE = "([^"]+)";', app)
        self.assertIsNotNone(worker, "WORKER_ROLE names the worker wire spelling")
        self.assertIsNotNone(reviewer, "REVIEWER_ROLE names the reviewer wire spelling")
        assert worker is not None and reviewer is not None
        self.assertEqual(worker.group(1), "worker")
        self.assertIn(worker.group(1), prompts.ROLES)
        self.assertEqual(reviewer.group(1), reviewrecord.REVIEWER_ROLE)
        self.assertIn(reviewer.group(1), prompts.ROLES)
        self.assertIn("row.role === WORKER_ROLE", app)
        self.assertIn("row.role !== REVIEWER_ROLE", app)
        self.assertIn("agent.role === WORKER_ROLE", app)
        role_reads = [
            line.strip()
            for line in app.splitlines()
            if ("row.role" in line or "agent.role" in line) and not line.strip().startswith("//")
        ]
        self.assertTrue(role_reads, "the pin covers every role read")
        for line in role_reads:
            for literal in ('"worker"', '"reviewer"', "'worker'", "'reviewer'"):
                self.assertNotIn(literal, line, line)

    def test_phone_folds_survive_a_poll(self):
        app = next_text("app.js")
        self.assertIn("state.folded", app)
        self.assertIn("Unfold", app)

    def test_blocked_card_guards_a_missing_blocker_list(self):
        app = next_text("app.js")
        self.assertIn("Array.isArray(row.blocked_by)", app)

    def test_one_hash_query_reader_for_every_route(self):
        app = next_text("app.js")
        self.assertIn("function hashQuery(raw)", app)
        self.assertNotIn("parseQuery(", app)
        # parseLogQuery delegates to the shared reader instead of parsing.
        self.assertIn("const query = hashQuery(raw);", app)
        # Link builders still use URLSearchParams; no route parses with it.
        self.assertEqual(app.count("new URLSearchParams"), 1, "one builder, no parser")

    def test_focus_band_stays_hidden_without_a_focus_section(self):
        app = next_text("app.js")
        self.assertIn("focus", app)
        self.assertIn("doc.focus", app)

    def test_statuses_are_glyphs_plus_words(self):
        app = next_text("app.js")
        self.assertIn("data-status", app)
        self.assertIn("setAttribute", app)
        # Status words reach cards through the shared server-word
        # reader in the agent pane module, which passes the snapshot
        # word through untouched: one owner, no per-view copies and
        # no client-side classifier.
        self.assertIn("rowStatus", app)
        self.assertNotIn("agentStatus", app)
        self.assertNotIn("function rowStatus(", app)
        self.assertIn("AGENT_STATUSES", next_text("agent.js"))

    def test_views_keep_landmarks_and_headings(self):
        app = next_text("app.js")
        self.assertIn("Tickets", app)
        self.assertIn("aria-label", app)
        self.assertIn('textEl("h1"', app)
        self.assertIn("aria-labelledby", app)
        self.assertIn('"role", "status"', app)


if __name__ == "__main__":
    unittest.main()
