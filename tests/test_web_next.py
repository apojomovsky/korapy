"""T1: the new UI shell at / (host mode), kept at /next for one release.

The redesigned web UI: the document answers `/` (and `/next`, the
one-release alias), its assets ride at `/ui/next/<name>`, the shared
modules at `/ui/api.js` and `/ui/fmt.js`, all served through the same
asset table, content types, ETags and security headers. The three
visual-system files ship byte-identical to the design copies;
`words.js` is the one table of UI words; the shell polls the snapshot
and dates everything from the snapshot's own `now`.

Offline: a real HTTP server on a loopback ephemeral port, spoken to
with `http.client`, plus source reads over the packaged
`korapy/web/next/` files and the design copies. No `gh`, no network
beyond loopback, no real state dirs.
"""

import hashlib
import http.client
import importlib.util
import json
import pathlib
import re
import threading
import unittest
from importlib import resources

from korapy import dashboard, needsyou, serve, tickets, webui

ROOT = pathlib.Path(__file__).resolve().parent.parent
DESIGN = ROOT / "docs" / "assets" / "ui-redesign"
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"

#: The one test-side copy of the shipped `web/next/` allowlist, with the
#: type each file is served as. A new shipped file is one row here; every
#: other web test reads NEXT_FILES or this table.
NEXT_CONTENT_TYPES = {
    "index.html": "text/html; charset=utf-8",
    "agent.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "home.js": "text/javascript; charset=utf-8",
    "words.js": "text/javascript; charset=utf-8",
    "tokens.css": "text/css; charset=utf-8",
    "components.css": "text/css; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
}

NEXT_FILES = tuple(NEXT_CONTENT_TYPES)
NEXT_JS_FILES = tuple(name for name in NEXT_FILES if name.endswith(".js"))

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)

RETIRED_WORDS = ["stale", "stalled", "active", "live", "unheld", "confirmed", "claimed"]


def web_bytes(name):
    # The one resolver for a packaged web file; next_* build on it.
    return resources.files("korapy").joinpath(f"web/{name}").read_bytes()


def web_text(name):
    return web_bytes(name).decode("utf-8")


def next_bytes(name):
    return web_bytes(f"next/{name}")


def next_text(name):
    return next_bytes(name).decode("utf-8")


def strip_full_line_comments(text):
    # Only full-line comments: a "//" inside a string literal
    # ("http://...") must not hide a same-line localStorage use.
    return re.sub(r"(?m)^[ \t]*//[^\n]*", "", text)


def storage_remainder(text):
    # Single resolver for the storage catch-all's strip-then-check
    # sequence: full-line comments first, then the allowed
    # get/set/remove calls. The guard and its pin both route through
    # here, so a later inline broad strip cannot bypass the pin.
    code = strip_full_line_comments(text)
    return re.sub(r"localStorage\.(?:getItem|setItem|removeItem)\(", "", code)


# One resolver for a direct storage call: both storage areas and any
# method name, with an empty first argument allowed, so a keyless wipe
# is a recorded call rather than an invisible one.
STORAGE_CALL = re.compile(r"((?:local|session)Storage)\.(\w+)\s*\(([^),]*)")


def storage_calls(text):
    """Every direct storage call as `(area, method, first argument)`."""
    return [(area, method, arg.strip()) for area, method, arg in STORAGE_CALL.findall(text)]


# One `key: value` entry of a flat JS object literal: a bare or quoted
# key, then a string in any quote style (escapes included) or a plain
# name or number.
OBJECT_ENTRY = re.compile(
    r"""\s*(?:(["'])(?P<quoted>[\w-]+)\1|(?P<bare>[\w$]+))\s*:\s*"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|[\w$.]+)\s*(?:,|\Z)"""
)


def object_keys(body):
    """The keys of a flat JS object literal body, in order.

    Raises on any entry it cannot read (shorthand, computed, spread,
    method, nested value), so no entry can slip past a key pin.
    """
    code = strip_full_line_comments(body).rstrip()
    keys = []
    pos = 0
    while pos < len(code):
        entry = OBJECT_ENTRY.match(code, pos)
        if entry is None:
            raise AssertionError(f"unreadable object entry: {code[pos:].strip()[:60]!r}")
        keys.append(entry["quoted"] or entry["bare"])
        pos = entry.end()
    return keys


def assert_shell_scripts_and_no_inline_code(case, text):
    """The shell's script, style and handler rules, for every guard.

    Exactly two external scripts: the theme script blocks (a deferred
    one runs after first paint, flashing stored-dark users with the
    light theme it exists to prevent), and the app is a module.
    """
    scripts = re.findall(r"<script\b[^>]*>", text)
    case.assertEqual(len(scripts), 2)
    theme, app = scripts
    case.assertIn('src="/ui/next/theme.js"', theme)
    for attr in (r"type\s*=", r"defer\b", r"async\b"):
        case.assertIsNone(
            re.search(r"\b" + attr, theme, re.IGNORECASE),
            "the theme script must block: no " + attr,
        )
    case.assertIn('src="/ui/next/app.js"', app)
    case.assertIn('type="module"', app)
    for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", text, re.S):
        case.assertEqual(match.group(1).strip(), "")
    case.assertIsNone(
        re.search(r"<style", text, re.IGNORECASE), "no inline style element in the shell"
    )
    case.assertIsNone(STYLE_ATTR.search(text), "no inline style attribute in the shell")
    case.assertIsNone(
        re.search(r"\son\w+\s*=", text, re.IGNORECASE), "no inline handler in the shell"
    )


def api_imports(text):
    # One resolver for the ../api.js named-import list: quotes
    # normalize, so single- and double-quoted specifiers match alike.
    return re.findall(r'import\s*\{([^}]*)\}\s*from\s*[\'"]\.\./api\.js[\'"]', text)


# One resolver for each poll-cadence import shape the pin denies: a
# namespace import, a dynamic import (backticks included: import()
# takes any expression), or a re-export would smuggle the cadence
# past the named-import denial. The pin and its positive control
# both route through these, so a silently edited pattern fails the
# control instead of staying green.
API_NAMESPACE_IMPORT = re.compile(r'import\s*\*\s*as\s+\w+\s+from\s*[\'"]\.\./api\.js[\'"]')
API_DYNAMIC_IMPORT = re.compile(r'import\s*\(\s*[\'"`]\.\./api\.js[\'"`]')
API_REEXPORT = re.compile(r'export\s+(?:\{[^}]*\}|\*)[\s\S]*from\s*[\'"]\.\./api\.js[\'"]')

POLL_MS_DECLARATION = re.compile(r"(const|let|var)\s+POLL_MS\s*=")
POLL_MS_VALUE = re.compile(r"\bPOLL_MS\s*=\s*\d+")
BACKOFF_MS_DECLARATION = re.compile(r"(const|let|var)\s+BACKOFF_MS\s*=")
BACKOFF_MS_VALUE = re.compile(r"\bBACKOFF_MS\s*=\s*[\d\[]")


# One resolver for "no inline style attribute": CSP style-src 'self'
# silently drops style=, and HTML allows whitespace around the "="
# in any case, so a plain "style=" substring check misses variants.
# The lookbehind keeps data-style (a legal data-* attribute) clean:
# "-" is a non-word char, so \b alone would match it as a boundary.
STYLE_ATTR = re.compile(r"(?<![-\w])style\s*=", re.IGNORECASE)


class NextCase(unittest.TestCase):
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


class NextAssetTable(unittest.TestCase):
    def test_next_files_match_the_served_table(self):
        # NEXT_FILES repeats the production allowlist: a file
        # added to webui but missing here would leave every loop over
        # NEXT_FILES green while shipping unpinned (un-404'd,
        # un-typed, un-clock-checked, un-storage-guarded). Exact
        # equality fails closed in both directions instead.
        assets = webui.load_assets()
        next_keys = {k for k in assets if k in ("/", "/next") or k.startswith("/ui/next/")}
        want = {"/", "/next"} | {f"/ui/next/{name}" for name in NEXT_FILES if name != "index.html"}
        self.assertEqual(next_keys, want)

    def test_every_expected_file_loads_non_empty_utf8(self):
        assets = webui.load_assets()
        want = ["/next"] + [f"/ui/next/{name}" for name in NEXT_FILES if name != "index.html"]
        for path in want:
            self.assertIn(path, assets, path)
            self.assertTrue(assets[path].data, path)
            assets[path].data.decode("utf-8")

    def test_content_types_are_exact(self):
        assets = webui.load_assets()
        for name, want in NEXT_CONTENT_TYPES.items():
            key = "/next" if name == "index.html" else f"/ui/next/{name}"
            self.assertEqual(assets[key].content_type, want, key)

    def test_etag_is_the_truncated_content_hash(self):
        assets = webui.load_assets()
        for name in NEXT_FILES:
            key = "/next" if name == "index.html" else f"/ui/next/{name}"
            asset = assets[key]
            want = '"' + hashlib.sha256(asset.data).hexdigest()[:32] + '"'
            self.assertEqual(asset.etag, want, key)

    def test_unknown_names_never_enter_the_table(self):
        table = webui.build_assets(
            {
                "index.html": b"<html></html>",
                "config.json": b"{}",
                "nope.js": b"alert(1)",
                "next/nope.js": b"alert(1)",
                "next/index.html": b"<html></html>",
            }
        )
        self.assertEqual(sorted(table), ["/", "/next"])

    def test_ui_path_covers_next(self):
        self.assertTrue(webui.is_ui_path("/next"))
        self.assertTrue(webui.is_ui_path("/ui/next/app.js"))
        self.assertTrue(webui.is_ui_path(webui.CONFIG_PATH))
        self.assertFalse(webui.is_ui_path("/next/"))
        self.assertFalse(webui.is_ui_path("/nextra"))


class NextDocumentServing(NextCase):
    def trivial_doc(self):
        return {"schema_version": 1}

    def test_next_returns_index_bytes_with_security_headers(self):
        server = self.start_server(self.trivial_doc)
        status, headers, body = self.fetch(server, "GET", "/next")
        self.assertEqual(status, 200)
        self.assertEqual(body, next_bytes("index.html"))
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(headers.get("Content-Security-Policy"), CSP)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(headers.get("Cache-Control"), "no-cache")
        self.assertIn("ETag", headers)

    def test_each_asset_returns_table_bytes_with_security_headers(self):
        server = self.start_server(self.trivial_doc)
        # Every shipped asset, index.html aside (it answers /next):
        # a file in the table but missing here could 404 or mistype.
        for name in [n for n in NEXT_FILES if n != "index.html"]:
            status, headers, body = self.fetch(server, "GET", f"/ui/next/{name}")
            self.assertEqual(status, 200, name)
            self.assertEqual(body, next_bytes(name), name)
            self.assertEqual(headers.get("Content-Type"), NEXT_CONTENT_TYPES[name], name)
            self.assertEqual(headers.get("Content-Security-Policy"), CSP, name)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", name)
            self.assertEqual(headers.get("Cache-Control"), "no-cache", name)
            self.assertIn("ETag", headers, name)

    def test_conditional_get_yields_304_with_empty_body(self):
        server = self.start_server(self.trivial_doc)
        _, headers, _ = self.fetch(server, "GET", "/next")
        etag = headers["ETag"]
        status, _, body = self.fetch(server, "GET", "/next", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        status, _, body = self.fetch(
            server, "GET", "/ui/next/app.js", headers={"If-None-Match": '"no-such-etag"'}
        )
        self.assertEqual(status, 200)
        self.assertTrue(body)

    def test_unknown_names_under_next_are_404(self):
        server = self.start_server(self.trivial_doc)
        for target in (
            "/ui/next/nope.js",
            "/ui/next/../app.js",
            "/ui/next//app.js",
            "/ui/next/app.js/",
            "/ui/next/index.html",
            "/next/",
        ):
            status, _, body = self.fetch(server, "GET", target)
            self.assertEqual(status, 404, target)
            self.assertEqual(json.loads(body), {"error": "not found"})

    def test_non_get_on_next_paths_is_405(self):
        server = self.start_server(self.trivial_doc)
        for target in ("/next", "/ui/next/app.js"):
            status, _, body = self.fetch(server, "POST", target)
            self.assertEqual(status, 405, target)
            self.assertIn("error", json.loads(body))

    def test_fixture_server_serves_next_and_the_fixture_now(self):
        server = self.start_server(serve.fixture_build(str(FIXTURE)))
        status, _, body = self.fetch(server, "GET", "/next")
        self.assertEqual(status, 200)
        self.assertIn("data as of", body.decode("utf-8"))
        status, _, body = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)
        doc = json.loads(body)
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(doc["fleet_header"]["now"], fixture["fleet_header"]["now"])

    def test_empty_asset_table_is_500_on_next_routes_only(self):
        from contextlib import redirect_stderr
        import io

        server = self.start_server(self.trivial_doc, web_files={})
        err = io.StringIO()
        with redirect_stderr(err):
            for target in ("/next", "/ui/next/app.js"):
                status, _, body = self.fetch(server, "GET", target)
                self.assertEqual(status, 500, target)
                self.assertEqual(json.loads(body), {"error": serve.UI_UNAVAILABLE})
        status, _, _ = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)


class NextSourceDiscipline(unittest.TestCase):
    def test_no_dangerous_sinks_or_external_references_in_next_sources(self):
        # Every shipped file: a later view ticket must trip this guard,
        # not slip an innerHTML or style= past it.
        for name in NEXT_FILES:
            text = next_text(name)
            if name == "home.js":
                # The one allowed URL-shaped literal: the SVG element
                # namespace for the limit meters, an identifier that is
                # never fetched. Exactly one site may name it.
                self.assertEqual(text.count('"http://www.w3.org/2000/svg"'), 1)
                text = text.replace('"http://www.w3.org/2000/svg"', "")
            self.assertNotIn("innerHTML", text, name)
            self.assertNotIn("eval(", text, name)
            self.assertNotIn("document.write", text, name)
            # The SVG namespace names the XML dialect for element
            # creation only; no request ever uses it.
            text = text.replace("http://www.w3.org/2000/svg", "")
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)

    def test_snapshot_now_is_the_only_clock_in_next_js(self):
        # Every shipped script: a Date.now() in a file this loop
        # skips would read the wall clock instead of the snapshot.
        for name in NEXT_JS_FILES:
            text = next_text(name)
            self.assertNotIn("Date.now()", text, name)
        app = next_text("app.js")
        self.assertIn("fleet_header", app)
        self.assertTrue("now_iso" in app or '"now"' in app, "freshness reads the snapshot now")

    def test_no_inline_style_vector_in_next_sources(self):
        # Every shipped file, index.html included: CSP style-src 'self'
        # silently drops a style= attribute, so the suite must catch it.
        for name in NEXT_FILES:
            text = next_text(name)
            self.assertNotIn(".style", text, name)
            self.assertIsNone(STYLE_ATTR.search(text), name)

    def test_style_attr_guard_catches_whitespace_and_case_variants(self):
        # STYLE_ATTR is the guard above: without the \s* and IGNORECASE,
        # '<div style = "x">' ships and the suite stays green.
        for probe in (
            '<div style="x">',
            '<div style = "x">',
            "<div STYLE=x>",
            '<div STYLE = "x">',
        ):
            self.assertIsNotNone(STYLE_ATTR.search(probe), probe)
        for clean in (
            "<div>",
            "list-style: none;",
            '<div data-style="x">',
            '<link rel="stylesheet" href="/ui/next/tokens.css">',
        ):
            self.assertIsNone(STYLE_ATTR.search(clean), clean)

    def test_running_now_prefers_the_server_summary(self):
        # The card reads the snapshot's agents_summary tallies, never
        # counting what the server did not send; row counting stays as
        # the fallback for older servers only. A new-schema document
        # with a missing or malformed summary reads as unavailable,
        # never as a guessed count that can disagree with the server.
        home = next_text("home.js")
        self.assertIn("agents_summary", home)
        self.assertIn("summaryCounts(doc)", home)
        self.assertIn("by_status", home)
        self.assertIn("by_role", home)
        self.assertIn("counted.roles", home)
        self.assertIn("roleText", home)
        self.assertIn("agent counts unavailable", home)
        self.assertIn('rowStatus(row) === "running"', home)

    def test_running_now_renders_activity_never_raw_doing(self):
        # No screen prints the raw command line: the Running-now rows,
        # the agent pane and the palette read the screen-safe phrase.
        home = next_text("home.js")
        self.assertIn("row.activity", home)
        self.assertNotIn("row.doing", home)
        agent = next_text("agent.js")
        self.assertIn("agent.activity", agent)
        self.assertNotIn("agent.doing", agent)
        app = next_text("app.js")
        self.assertIn("row.activity", app)
        self.assertNotIn("row.doing", app)

    def test_token_key_has_a_single_resolver(self):
        app = next_text("app.js")
        imports = api_imports(app)
        self.assertTrue(imports, "app.js imports from ../api.js")
        self.assertIn("TOKEN_KEY", " ".join(imports))
        self.assertIn("getItem(TOKEN_KEY)", app)
        for name in NEXT_FILES:
            text = next_text(name)
            self.assertNotIn('"korapy.token"', text, name)

    def test_token_prompt_verifies_before_saving(self):
        html = next_text("index.html")
        for token_id in ("token-btn", "token", "token-input", "token-save", "token-forget"):
            self.assertIn('id="' + token_id + '"', html)
        app = next_text("app.js")
        imports = api_imports(app)
        self.assertTrue(imports, "app.js imports from ../api.js")
        for name in ("saveToken", "forgetToken", "loadVersion"):
            self.assertIn(name, " ".join(imports))
        self.assertIn('getElementById("token-btn")', app)
        self.assertIn("Wrong token: this server answered 401.", app)
        self.assertLess(
            app.index("loadVersion("),
            app.index("saveToken("),
            "the save path verifies before persisting",
        )
        self.assertIn("showToken(", app)

    def test_poll_cadence_has_a_single_resolver(self):
        # The cadence resolves once in ../api.js (BACKOFF_MS/nextDelay):
        # the shell schedules through nextDelay, so a POLL_MS import
        # here would be dead code, a BACKOFF_MS import a schedule around
        # nextDelay, and a local constant a second resolver. A namespace
        # import, a dynamic import, or a re-export would smuggle either
        # cadence in past the named-import denial, so all three are
        # denied too. Quotes normalize:
        # single- and double-quoted specifiers match alike. Names match
        # exactly: PEEK_POLL_MS is a live export of the same module and
        # must not trip the POLL_MS denial.
        app = next_text("app.js")
        imports = api_imports(app)
        self.assertTrue(imports, "app.js imports from ../api.js")
        self.assertIsNone(API_NAMESPACE_IMPORT.search(app))
        self.assertIsNone(API_DYNAMIC_IMPORT.search(app))
        self.assertIsNone(API_REEXPORT.search(app))
        names = [
            side
            for chunk in imports
            for spec in chunk.split(",")
            if spec.strip()
            for side in re.split(r"\s+as\s+", spec.strip())
        ]
        self.assertIn("nextDelay", names)
        self.assertNotIn("POLL_MS", names)
        self.assertNotIn("BACKOFF_MS", names)
        # A local constant anywhere is a second resolver, so the
        # declaration and value denials run over every shipped file.
        for name in NEXT_FILES:
            text = next_text(name)
            self.assertIsNone(POLL_MS_DECLARATION.search(text), name)
            self.assertIsNone(POLL_MS_VALUE.search(text), name)
            self.assertIsNone(BACKOFF_MS_DECLARATION.search(text), name)
            self.assertIsNone(BACKOFF_MS_VALUE.search(text), name)
        # PEEK_POLL_MS is a live export of ../api.js: the value denial
        # above must not trip on its name.
        self.assertIsNone(POLL_MS_VALUE.search("PEEK_POLL_MS = 3000"))

    def test_poll_cadence_denials_fire(self):
        # Positive control for the pin above: every denial must fire
        # on a synthetic dirty string, so a silently broken pattern
        # fails here instead of staying green on clean sources.
        self.assertIsNotNone(API_DYNAMIC_IMPORT.search('await import("../api.js")'))
        self.assertIsNotNone(API_DYNAMIC_IMPORT.search("await import('../api.js')"))
        self.assertIsNotNone(API_DYNAMIC_IMPORT.search("await import(`../api.js`)"))
        self.assertIsNotNone(API_NAMESPACE_IMPORT.search('import * as api from "../api.js"'))
        self.assertIsNotNone(API_REEXPORT.search("export { POLL_MS } from '../api.js'"))
        self.assertIsNotNone(API_REEXPORT.search('export * from "../api.js"'))
        self.assertIsNotNone(API_REEXPORT.search('export * as ns from "../api.js"'))
        # A newline before `from` stays valid JS, so it must not
        # bypass the denial.
        self.assertIsNotNone(API_REEXPORT.search("export { POLL_MS }\nfrom '../api.js'"))
        self.assertIsNotNone(API_REEXPORT.search('export *\nfrom "../api.js"'))
        names = [
            side
            for chunk in api_imports("import { POLL_MS } from '../api.js'")
            for spec in chunk.split(",")
            if spec.strip()
            for side in re.split(r"\s+as\s+", spec.strip())
        ]
        self.assertIn("POLL_MS", names)
        self.assertIsNotNone(POLL_MS_DECLARATION.search("const POLL_MS = 5000"))
        self.assertIsNotNone(POLL_MS_DECLARATION.search("let POLL_MS = 5000"))
        self.assertIsNotNone(POLL_MS_DECLARATION.search("var POLL_MS = 5000"))
        self.assertIsNotNone(POLL_MS_VALUE.search("POLL_MS = 5000"))
        self.assertIsNotNone(BACKOFF_MS_DECLARATION.search("const BACKOFF_MS = [1]"))
        self.assertIsNotNone(BACKOFF_MS_VALUE.search("BACKOFF_MS = [5000]"))
        self.assertIsNotNone(BACKOFF_MS_VALUE.search("BACKOFF_MS = 5000"))
        # ... but the value denials still match exactly: a longer name
        # ending in a cadence name stays clean.
        self.assertIsNone(POLL_MS_VALUE.search("PEEK_POLL_MS = 3000"))
        self.assertIsNone(BACKOFF_MS_VALUE.search("FOO_BACKOFF_MS = 5"))

    def test_only_theme_and_token_touch_storage(self):
        # Literal keys: only the theme preference names one inline. The
        # token key arrives through the shared TOKEN_KEY import, whose
        # import and use are pinned in
        # test_token_key_has_a_single_resolver, so a bare token literal
        # here would be a second resolver. Pin the direct localStorage
        # call sites by method and key too: a later read through another
        # imported constant must fail here instead of staying green, and
        # so must turning the single token read into a write. The pin
        # alone fails open on keyless or aliased access, so also deny
        # the shapes it cannot see: another storage area, a keyless
        # wipe, a bracketed method, and any other localStorage use.
        # Full-line comments are stripped before the last check because
        # theme.js documents its key in prose ("localStorage key ...").
        # Only full-line comments: a "//" inside a string literal
        # ("http://...") must not hide a same-line localStorage use.
        found = set()
        direct = {}
        # Every shipped file: a key or call site in a file this loop
        # skips would read or write storage behind this guard.
        for name in NEXT_FILES:
            text = next_text(name)
            found.update(re.findall(r"korapy\.[A-Za-z_]+", text))
            if calls := storage_calls(text):
                direct[name] = calls
            self.assertNotIn("sessionStorage", text, name)
            self.assertIsNone(re.search(r"\.clear\s*\(", text), name)
            self.assertIsNone(re.search(r"localStorage\s*\[", text), name)
            # Keep routing through storage_remainder: an inline broad
            # "//..." strip here would hide a same-line "http://..."
            # localStorage use that the pin below keeps visible.
            code = storage_remainder(text)
            self.assertNotIn("localStorage", code, name)
        self.assertEqual(found, {"korapy.theme"})
        self.assertEqual(
            direct,
            {
                "app.js": [("localStorage", "getItem", "TOKEN_KEY")],
                "theme.js": [
                    ("localStorage", "getItem", "KEY"),
                    ("localStorage", "setItem", "KEY"),
                ],
            },
        )

    def test_storage_calls_records_every_area_method_and_empty_argument(self):
        for probe, want in (
            ("window.localStorage.clear();", ("localStorage", "clear", "")),
            ("localStorage.key(0)", ("localStorage", "key", "0")),
            ('sessionStorage.setItem("k", v)', ("sessionStorage", "setItem", '"k"')),
            ("localStorage.removeItem (KEY)", ("localStorage", "removeItem", "KEY")),
        ):
            with self.subTest(probe=probe):
                self.assertEqual(storage_calls(probe), [want])

    def test_storage_strip_keeps_same_line_url_use(self):
        # The storage catch-all runs the guard's full strip-then-check
        # sequence (not the strip helper alone): the theme.js prose
        # line goes, an allowed same-line "http://..." getItem use is
        # blanked as allowed, but a same-line "http://..." use outside
        # the allowed calls must survive so the guard flags it. A
        # broad "//..." strip would hide that third line, so without
        # this pin a later inline broad strip at the guard keeps the
        # suite green on current sources while hiding such a line.
        prose = '//   localStorage key "korapy.theme".\n'
        self.assertNotIn("localStorage", storage_remainder(prose))
        allowed = 'const u = "http://example.com/x"; window.localStorage.getItem("k");\n'
        self.assertNotIn("localStorage", storage_remainder(allowed))
        tricky = 'const u = "http://example.com/x"; window.localStorage.length;\n'
        self.assertIn("localStorage", storage_remainder(tricky))
        # The line is tricky because the old broad strip hides it.
        self.assertNotIn("localStorage", re.sub(r"//[^\n]*", "", tricky))

    def test_no_external_references_in_next_html_or_css(self):
        for name in ("index.html", "tokens.css", "components.css"):
            text = next_text(name)
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)

    def test_theme_script_runs_before_first_paint(self):
        text = next_text("index.html")
        assert_shell_scripts_and_no_inline_code(self, text)
        head_end = text.find("</head>")
        body_start = text.find("<body")
        self.assertGreater(head_end, 0)
        self.assertGreater(body_start, head_end)
        self.assertLess(text.find('<script src="/ui/next/theme.js"'), head_end)
        self.assertLess(text.find('<script src="/ui/next/theme.js"'), body_start)

    def test_shell_guard_trips_on_each_nonblocking_or_inline_variant(self):
        # The guard is shared with test_webui: prove it on the shell's
        # own text, one regression at a time.
        text = next_text("index.html")
        tag = '<script src="/ui/next/theme.js"'
        self.assertEqual(text.count(tag), 1)
        for attr in ("defer", "async", "DEFER", 'type="module"', "TYPE = module"):
            with self.subTest(attr=attr), self.assertRaisesRegex(AssertionError, "must block"):
                assert_shell_scripts_and_no_inline_code(self, text.replace(tag, f"{tag} {attr}"))
        for probe in ("<STYLE>", '<div STYLE = "x">', '<div ONCLICK = "x">'):
            with self.subTest(probe=probe), self.assertRaisesRegex(AssertionError, "no inline"):
                assert_shell_scripts_and_no_inline_code(self, text + probe)
        with self.assertRaises(AssertionError):
            assert_shell_scripts_and_no_inline_code(
                self, text.replace("></script>", ">run()</script>", 1)
            )

    def test_stylesheets_load_before_the_theme_script(self):
        text = next_text("index.html")
        tokens = text.find('<link rel="stylesheet" href="/ui/next/tokens.css">')
        components = text.find('<link rel="stylesheet" href="/ui/next/components.css">')
        theme = text.find('<script src="/ui/next/theme.js">')
        self.assertGreater(tokens, -1)
        self.assertGreater(components, tokens)
        self.assertGreater(theme, components)

    def test_shell_names_the_four_views_and_the_theme_toggle(self):
        text = next_text("index.html")
        for view in ("Home", "Tickets", "Limits", "Log"):
            self.assertIn(view, text)
        self.assertIn("data-theme-toggle", text)
        for pref in ("light", "dark", "system"):
            self.assertIn(f'data-theme-set="{pref}"', text)
        self.assertIn("bottom-nav", text)
        self.assertIn("data as of", text)
        self.assertIn('role="status"', text)
        self.assertIn("banner", text)

    def test_router_covers_the_section_3_routes(self):
        app = next_text("app.js")
        for route in ("#/", "#/tickets", "#/limits", "#/log", "#/t/", "#/a/"):
            self.assertIn(route, app)
        self.assertIn("aria-current", app)
        self.assertIn("Unknown view", app)

    def test_views_table_matches_the_shell_nav_and_titles(self):
        # VIEWS feeds the command palette while index.html carries two
        # navs, placeholderView its own titles map and parseRoute its own
        # branches: a view added to one copy but not the others fails
        # here instead of drifting silently.
        app = next_text("app.js")
        match = re.search(r"const VIEWS = \[(.*?)\];", app, re.S)
        self.assertIsNotNone(match, "the VIEWS table")
        assert match is not None
        entries = re.findall(
            r'\{\s*id:\s*"([^"]+)",\s*title:\s*"([^"]+)",\s*hash:\s*"([^"]+)"\s*\}',
            match.group(1),
        )
        self.assertEqual(len(entries), 4)
        shell = next_text("index.html")
        titles = function_body(app, "placeholderView")
        routes = function_body(app, "parseRoute")
        for view_id, title, hash_ in entries:
            self.assertEqual(shell.count(f'data-view="{view_id}"'), 2, view_id)
            self.assertIn(f'href="{hash_}" data-view="{view_id}"', shell, view_id)
            self.assertIn(f'{view_id}: "{title}"', titles, view_id)
            self.assertIn(f'"{hash_}"', routes, hash_)
        # Reverse: a view added to the navs but not to VIEWS must fail
        # too, so neither copy can drift on its own. The placeholderView
        # titles map joins the same pin with its one known extra,
        # "ticket" (parseRoute keeps its detail routes, so only it stays
        # out of this exact equality).
        nav_ids = re.findall(r'data-view="([^"]+)"', shell)
        self.assertEqual(sorted(set(nav_ids)), sorted(view_id for view_id, _, _ in entries))
        # Reverse, titles side: a key added to the placeholderView
        # titles map but not to VIEWS must fail too. "ticket" is the
        # one documented extra: a detail route with a parseRoute
        # branch and a PLACEHOLDERS line, but no nav entry and no
        # VIEWS row.
        titles_map = re.search(r"const titles = \{(.*?)\};", titles, re.S)
        self.assertIsNotNone(titles_map, "the placeholderView titles map")
        assert titles_map is not None
        self.assertEqual(
            sorted(object_keys(titles_map.group(1))),
            sorted([view_id for view_id, _, _ in entries] + ["ticket"]),
        )
        # PLACEHOLDERS, both directions: a line for every known route
        # but "limits" and "log", which intentionally have none and
        # would read the "home" line through the fallback, so that
        # entry and the fallback itself must stay.
        placeholders = re.search(r"const PLACEHOLDERS = \{(.*?)\n\};", app, re.S)
        self.assertIsNotNone(placeholders, "the PLACEHOLDERS table")
        assert placeholders is not None
        without_line = {"limits", "log"}
        self.assertEqual(
            sorted(object_keys(placeholders.group(1))),
            sorted({view_id for view_id, _, _ in entries} - without_line | {"ticket"}),
        )
        self.assertIn("PLACEHOLDERS[route.view] || PLACEHOLDERS.home", titles)
        # Reverse, routes side: a branch for a view outside the known
        # set must fail too. "#/log" delegates to parseLogQuery, so
        # "log" lives there, not in this body; "ticket" and "agent"
        # are detail routes with no nav entry and no VIEWS row.
        route_views = re.findall(r'view:\s*"([^"]+)"', routes)
        self.assertEqual(sorted(set(route_views)), ["agent", "home", "limits", "ticket", "tickets"])
        log_query = function_body(app, "parseLogQuery")
        self.assertIn('view: "log"', log_query)
        # Reverse, hashes side: a hash added to parseRoute but not to
        # VIEWS must fail too. "#" is the empty-hash edge, #needs,
        # #running and #ended are legacy home aliases, and #/t/ and
        # #/a/ are the detail routes with no VIEWS row.
        route_hashes = re.findall(r'"(#[^"]*)"', routes)
        self.assertEqual(
            sorted(set(route_hashes)),
            sorted(
                ["#", "#/", "#/tickets", "#/limits", "#/log", "#/t/", "#/a/"]
                + ["#needs", "#running", "#ended"]
            ),
        )
        keys = re.search(r"export const KEYS = \[(.*?)\];", app, re.S)
        self.assertIsNotNone(keys, "the KEYS table")
        assert keys is not None
        goes = re.findall(r'go:\s*"([^"]+)"', keys.group(1))
        self.assertEqual(sorted(goes), sorted(hash_ for _, _, hash_ in entries))

    def test_object_keys_reads_every_quote_and_value_style(self):
        body = """
          // note: a comment names no key
          home: "Home: the first",
          'log': 'Log',
          "ticket": `Ticket`,
          foo: TITLE,
        """
        self.assertEqual(object_keys(body), ["home", "log", "ticket", "foo"])
        # An escaped quote does not end the value, so neither the colon
        # after it nor the next entry is misread.
        escaped = r'''home: "a \", b: c", log: 'it\'s: x', ticket: "T"'''
        self.assertEqual(object_keys(escaped), ["home", "log", "ticket"])

    def test_object_keys_refuses_an_entry_it_cannot_read(self):
        for entry in ("foo", '["foo"]: "x"', "...X", "foo() {}", 'foo: { bar: "x" }'):
            for body in (f'home: "Home", {entry}, log: "Log"', f'home: "Home",\n{entry},\n'):
                with self.subTest(body=body):
                    with self.assertRaisesRegex(AssertionError, "unreadable object entry"):
                        object_keys(body)

    def test_offline_state_greys_the_page(self):
        app = next_text("app.js")
        self.assertIn("data-offline", app)
        shell = next_text("index.html")
        self.assertIn('role="alert"', shell)
        # The greying itself lives in CSS: without the rule below,
        # setting data-offline would leave a connected-looking page.
        css = next_text("components.css")
        at = css.find('[data-offline="true"]')
        self.assertGreater(at, -1, "the offline rule still greys the page")
        self.assertIn("grayscale", css[at : at + 300])
        # The banner names the data age, so stale data reads as stale.
        self.assertIn("showing data from ", app)
        self.assertIn(" ago.", function_body(app, "renderOffline"))

    def test_needs_token_banner_names_stale_data(self):
        # A 401 after good polls leaves the last snapshot on screen,
        # so the banner must not read as if there were no data: with
        # a stale snapshot it names its age, like the unreachable
        # branch does, and keeps the paste-it wording for no data.
        app = next_text("app.js")
        body = function_body(app, "renderOffline")
        needs = body.find("state.needsToken")
        self.assertGreater(needs, -1, "renderOffline names the 401 branch")
        branch = body[needs : body.find("} else if", needs)]
        null = branch.find("state.snapshotNowS === null")
        self.assertGreater(
            null,
            -1,
            "the 401 branch keeps stale data on screen, so it checks for it",
        )
        paste = branch.find("Choose Token to paste it.")
        self.assertGreater(paste, null, "no data keeps the paste-it wording")
        inner_else = branch.find("} else {", null)
        self.assertGreater(inner_else, paste, "the paste-it wording sits in the null consequent")
        stale = branch.find("formatSpan(state.ageS)")
        self.assertGreater(stale, inner_else, "stale data names its age after the else")

    def test_freshness_clock_is_utc_and_names_the_zone(self):
        app = next_text("app.js")
        body = function_body(app, "formatTime")
        for getter in (".getUTCHours()", ".getUTCMinutes()", ".getUTCSeconds()"):
            self.assertIn(getter, body)
        for local in (".getHours()", ".getMinutes()", ".getSeconds()"):
            self.assertNotIn(local, body)
        freshness = function_body(app, "renderFreshness")
        self.assertIn("UTC", freshness)

    def test_agent_route_keeps_the_last_nav_tab_marked(self):
        app = next_text("app.js")
        self.assertIn("lastNavTab", app)
        body = function_body(app, "renderNav")
        self.assertIn('"agent"', body)
        self.assertIn("lastNavTab", body)
        self.assertIn("aria-current", body)

    def test_freshness_uses_the_fixture_time_not_just_now(self):
        shell = next_text("index.html")
        app = next_text("app.js")
        self.assertIn("data as of", shell)
        self.assertIn("data as of", app)
        for name in NEXT_FILES:
            text = next_text(name)
            self.assertNotIn("just now", text, name)

    def test_words_table_matches_the_section_2_vocabulary(self):
        text = next_text("words.js")

        def keys_of(const):
            match = re.search(const + r"\s*=\s*(.*?);", text, re.S)
            self.assertIsNotNone(match, const)
            assert match is not None
            return re.findall(r'"([^"]+)"\s*:', match.group(1))

        found = re.search(r"STAGES\s*=\s*\[(.*?)\];", text, re.S)
        self.assertIsNotNone(found, "STAGES")
        assert found is not None
        stages = re.findall(r'"([^"]+)"', found.group(1))
        # The stages are the server's vocabulary, not a copy of it: a
        # new server stage fails here until the word table learns it.
        self.assertEqual(stages, list(tickets.STAGES))
        self.assertEqual(keys_of("AGENT_STATUSES"), list(dashboard.STATUSES))
        # The kinds are the server's vocabulary, not a copy of it: a new
        # server kind fails here until the word table learns its meaning.
        self.assertEqual(keys_of("NEEDS_YOU_KINDS"), list(needsyou.KINDS))
        # The status word is decided on the server: no classifier and
        # no quiet-bound fallback live in this shell.
        self.assertNotIn("QUIET_AFTER_S", text)

    def test_retired_words_are_absent_from_words(self):
        text = next_text("words.js")
        for word in RETIRED_WORDS:
            self.assertNotIn(f'"{word}"', text, word)

    def test_theme_resolves_an_unset_preference_to_light(self):
        theme = next_text("theme.js")
        self.assertIn("korapy.theme", theme)
        self.assertIn('|| "light"', theme)
        self.assertIn('p === "system"', theme)


class NextVisualSystem(unittest.TestCase):
    def test_phone_segmented_buttons_meet_the_tap_target(self):
        text = next_text("components.css")
        at = text.find("@media (max-width: 760px)")
        self.assertGreater(at, -1)
        block = self._media_block(text, at)
        match = re.search(r"\.seg button\s*\{([^}]*)\}", block)
        self.assertIsNotNone(match, "the phone block sizes .seg button")
        assert match is not None
        body = match.group(1)
        self.assertIsNotNone(re.search(r"min-width\s*:\s*var\(--tap\)", body))
        self.assertIsNotNone(re.search(r"height\s*:\s*var\(--tap\)", body))

    def test_phone_verdict_pills_and_card_actions_meet_the_tap_target(self):
        text = next_text("components.css")
        at = text.find("@media (max-width: 760px)")
        self.assertGreater(at, -1)
        block = self._media_block(text, at)
        # Bare links carry the verdict pills and the card actions: on
        # phones they get the full tap height with centered content.
        for selector in (r"\.verdict__chips a", r"\.card__action"):
            match = re.search(selector + r"\s*\{([^}]*)\}", block)
            self.assertIsNotNone(match, "the phone block sizes " + selector)
            assert match is not None
            body = match.group(1)
            self.assertIsNotNone(re.search(r"min-height\s*:\s*var\(--tap\)", body), selector)
            self.assertIsNotNone(re.search(r"align-items\s*:\s*center", body), selector)

    def test_shipped_files_are_byte_identical_to_the_design_copies(self):
        for name in ("tokens.css", "components.css", "theme.js"):
            shipped = next_bytes(name)
            designed = (DESIGN / name).read_bytes()
            self.assertEqual(shipped, designed, name)

    def test_contrast_over_shipped_tokens_meets_wcag_aa(self):
        spec = importlib.util.spec_from_file_location("redesign_contrast", DESIGN / "contrast.py")
        assert spec is not None and spec.loader is not None
        contrast = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(contrast)
        themes = contrast.blocks(next_text("tokens.css"))
        failures = []
        for fg, bg, need, what in contrast.PAIRS:
            for theme in ("light", "dark"):
                ratio = contrast.ratio(themes[theme][fg], themes[theme][bg])
                if ratio < need:
                    failures.append(f"{fg} on {bg} [{theme}]: {ratio:.2f} < {need} ({what})")
        self.assertEqual(failures, [])

    def test_reduced_motion_disables_animation_and_collapses_durations(self):
        tokens = next_text("tokens.css")
        names = {"--" + name for name in re.findall(r"--(dur-[\w-]+)\s*:", tokens)}
        self.assertTrue(names, "the token file defines durations")
        at = tokens.find("@media (prefers-reduced-motion: reduce)")
        self.assertGreater(at, -1)
        block = self._media_block(tokens, at)
        for name in names:
            self.assertIsNotNone(re.search(re.escape(name) + r"\s*:\s*0ms\s*;", block), name)
        components = next_text("components.css")
        at = components.find("@media (prefers-reduced-motion: reduce)")
        self.assertGreater(at, -1)
        block = self._media_block(components, at)
        self.assertIn("animation: none", block)
        self.assertIn("transition: none", block)

    def _media_block(self, text, at):
        start = text.find("{", at)
        depth = 0
        for pos in range(start, len(text)):
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}":
                depth -= 1
                if depth == 0:
                    return text[start:pos]
        raise AssertionError("unbalanced braces in media block")


class RootServesNewShell(NextCase):
    def test_root_serves_the_new_shell(self):
        server = self.start_server(lambda: {"schema_version": 1})
        status, headers, body = self.fetch(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, next_bytes("index.html"))
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")

    def test_old_asset_paths_are_gone(self):
        server = self.start_server(lambda: {"schema_version": 1})
        for target in ("/ui/app.js", "/ui/app.css", "/ui/views.js", "/ui/index.html"):
            status, _, body = self.fetch(server, "GET", target)
            self.assertEqual(status, 404, target)
            self.assertEqual(json.loads(body), {"error": "not found"})


def function_body(source, name):
    match = re.search(
        r"(?:export )?function " + re.escape(name) + r"\(.*?^\}",
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None, "no function " + name
    return match.group(0)


def js_body(text, signature):
    start = text.find(signature)
    assert start > -1, signature
    end = text.find("\n}\n", start)
    assert end > start, signature
    return text[start:end]
