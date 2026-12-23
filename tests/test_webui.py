"""W1: static serving and the shell, now the new UI (ticket 856).

`/` serves `web/next/`; `/next` stays one release as an alias serving
the same files; `/ui/api.js` and `/ui/fmt.js` are the shared modules
the new views import. The old shell (`index.html`, `app.css`, `app.js`,
`views.js`) is gone, and the asset table lists only the new files.

Offline: a real HTTP server on a loopback ephemeral port, spoken to
with `http.client`, plus source-discipline reads over the packaged
`korapy/web/` files. No `gh`, no network beyond loopback, no real
state dirs.
"""

import contextlib
import hashlib
import http.client
import io
import json
import pathlib
import re
import threading
import unittest
from importlib import resources

from korapy import serve
from tests.test_web_next import STYLE_ATTR, next_bytes, strip_full_line_comments


def shared_storage_remainder(text):
    # Single resolver for the shared-module storage catch-all's
    # strip-then-check sequence: full-line comments first, then the
    # allowed set/remove calls through TOKEN_KEY. The guard and its
    # pin both route through here, so a later inline broad strip
    # cannot bypass the pin.
    code = strip_full_line_comments(text)
    return re.sub(
        r"localStorage\.(?:setItem|removeItem)\s*\(\s*TOKEN_KEY",
        "",
        code,
    )


CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self'; connect-src 'self'; font-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)

#: The shared modules at `/ui/<name>`: the only old paths that survive
#: the switch, because the new views import them.
SHARED_FILES = ("api.js", "fmt.js")

#: The new shell: the document plus its assets under `/ui/next/<name>`.
NEXT_FILES = (
    "index.html",
    "agent.js",
    "app.js",
    "home.js",
    "words.js",
    "tokens.css",
    "components.css",
    "theme.js",
)

CONTENT_TYPES = {
    "api.js": "text/javascript; charset=utf-8",
    "fmt.js": "text/javascript; charset=utf-8",
    "index.html": "text/html; charset=utf-8",
    "agent.js": "text/javascript; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "home.js": "text/javascript; charset=utf-8",
    "words.js": "text/javascript; charset=utf-8",
    "tokens.css": "text/css; charset=utf-8",
    "components.css": "text/css; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
}


def web_bytes(name):
    return resources.files("korapy").joinpath(f"web/{name}").read_bytes()


def trivial_doc():
    return {"schema_version": 1}


class WebCase(unittest.TestCase):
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


class AssetTable(unittest.TestCase):
    def test_table_lists_only_the_new_files(self):
        from korapy import webui

        assets = webui.load_assets()
        # The switch: `/` serves the new shell, `/next` aliases it for
        # one release, the shared modules ride at `/ui/<name>`, and no
        # file of the old UI remains in the table.
        want = (
            ["/", "/next"]
            + [f"/ui/{name}" for name in SHARED_FILES]
            + [f"/ui/next/{name}" for name in NEXT_FILES if name != "index.html"]
        )
        self.assertEqual(sorted(assets), sorted(want))
        for path, asset in assets.items():
            self.assertTrue(asset.data, path)
            asset.data.decode("utf-8")

    def test_root_and_next_serve_the_same_document(self):
        from korapy import webui

        assets = webui.load_assets()
        self.assertEqual(assets["/"].data, assets["/next"].data)
        self.assertEqual(assets["/"].data, next_bytes("index.html"))

    def test_content_types_are_exact(self):
        from korapy import webui

        assets = webui.load_assets()
        for name in SHARED_FILES:
            self.assertEqual(assets[f"/ui/{name}"].content_type, CONTENT_TYPES[name], name)
        for name in NEXT_FILES:
            key = "/next" if name == "index.html" else f"/ui/next/{name}"
            self.assertEqual(assets[key].content_type, CONTENT_TYPES[name], key)

    def test_etag_is_the_truncated_content_hash(self):
        from korapy import webui

        assets = webui.load_assets()
        for path, asset in assets.items():
            want = '"' + hashlib.sha256(asset.data).hexdigest()[:32] + '"'
            self.assertEqual(asset.etag, want, path)

    def test_config_body_carries_mode_and_api_only(self):
        from korapy import webui

        body = json.loads(webui.config_body(serve.API_VERSION))
        self.assertEqual(body, {"mode": "host", "api": serve.API_VERSION})

    def test_config_path_is_one_constant(self):
        import pathlib
        from importlib.util import find_spec

        from korapy import webui

        self.assertEqual(webui.CONFIG_PATH, "/ui/config.json")
        self.assertTrue(webui.is_ui_path(webui.CONFIG_PATH))
        spec = find_spec("korapy.serve")
        assert spec is not None and spec.origin is not None
        text = pathlib.Path(spec.origin).read_text()
        self.assertIn("webui.CONFIG_PATH", text)
        self.assertNotIn('"/ui/config.json"', text)


class DocumentServing(WebCase):
    def test_root_returns_the_new_shell_with_security_headers(self):
        server = self.start_server(trivial_doc)
        status, headers, body = self.fetch(server, "GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, next_bytes("index.html"))
        self.assertEqual(headers.get("Content-Type"), "text/html; charset=utf-8")
        self.assertEqual(headers.get("Content-Security-Policy"), CSP)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(headers.get("Cache-Control"), "no-cache")
        self.assertIn("ETag", headers)

    def test_next_alias_serves_the_same_shell(self):
        server = self.start_server(trivial_doc)
        status, headers, body = self.fetch(server, "GET", "/next")
        self.assertEqual(status, 200)
        self.assertEqual(body, next_bytes("index.html"))
        self.assertEqual(headers.get("Content-Security-Policy"), CSP)
        self.assertIn("ETag", headers)
        _, root_headers, root_body = self.fetch(server, "GET", "/")
        self.assertEqual(body, root_body)
        self.assertEqual(headers["ETag"], root_headers["ETag"])

    def test_each_asset_returns_table_bytes_with_security_headers(self):
        server = self.start_server(trivial_doc)
        for name in SHARED_FILES:
            status, headers, body = self.fetch(server, "GET", f"/ui/{name}")
            self.assertEqual(status, 200, name)
            self.assertEqual(body, web_bytes(name), name)
            self.assertEqual(headers.get("Content-Type"), CONTENT_TYPES[name], name)
            self.assertEqual(headers.get("Content-Security-Policy"), CSP, name)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", name)
            self.assertEqual(headers.get("Cache-Control"), "no-cache", name)
            self.assertIn("ETag", headers, name)
        for name in NEXT_FILES:
            if name == "index.html":
                continue
            status, headers, body = self.fetch(server, "GET", f"/ui/next/{name}")
            self.assertEqual(status, 200, name)
            self.assertEqual(body, next_bytes(name), name)
            self.assertEqual(headers.get("Content-Type"), CONTENT_TYPES[name], name)
            self.assertEqual(headers.get("Content-Security-Policy"), CSP, name)
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", name)
            self.assertEqual(headers.get("Cache-Control"), "no-cache", name)
            self.assertIn("ETag", headers, name)

    def test_conditional_get_yields_304_with_empty_body(self):
        server = self.start_server(trivial_doc)
        _, headers, _ = self.fetch(server, "GET", "/")
        etag = headers["ETag"]
        status, _, body = self.fetch(server, "GET", "/", headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        status, _, body = self.fetch(
            server, "GET", "/ui/next/app.js", headers={"If-None-Match": '"no-such-etag"'}
        )
        self.assertEqual(status, 200)
        self.assertTrue(body)

    def test_old_ui_paths_are_gone(self):
        server = self.start_server(trivial_doc)
        for target in (
            "/ui/app.js",
            "/ui/app.css",
            "/ui/views.js",
            "/ui/index.html",
            "/ui/api.js/",
            "/ui/next/index.html",
            "/next/",
        ):
            status, _, body = self.fetch(server, "GET", target)
            self.assertEqual(status, 404, target)
            self.assertEqual(json.loads(body), {"error": "not found"})

    def test_unknown_and_traversal_paths_under_ui_are_404(self):
        server = self.start_server(trivial_doc)
        for target in (
            "/ui/nope.js",
            "/ui/../serve.py",
            "/ui/%2e%2e/serve.py",
            "/ui//api.js",
            "/ui\\.api.js",
            "/ui/next/../api.js",
            "/ui/next//app.js",
            "/ui/next/app.js/",
        ):
            status, _, body = self.fetch(server, "GET", target)
            self.assertEqual(status, 404, target)
            self.assertEqual(json.loads(body), {"error": "not found"})

    def test_config_returns_mode_and_the_served_api_version(self):
        server = self.start_server(trivial_doc)
        status, headers, body = self.fetch(server, "GET", "/ui/config.json")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload, {"mode": "host", "api": serve.API_VERSION})
        self.assertNotIn("schema_version", payload)
        _, _, version_body = self.fetch(server, "GET", "/v1/version")
        self.assertEqual(payload["api"], json.loads(version_body)["api"])
        self.assertEqual(headers.get("Content-Type"), "application/json")
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")


class MethodPrecedence(WebCase):
    def test_non_get_on_ui_paths_is_405_with_or_without_a_token(self):
        for token in (None, "tok-1"):
            server = self.start_server(
                trivial_doc,
                token_required=True,
                token_reader=lambda: "tok-1",
            )
            headers = {} if token is None else {"Authorization": f"Bearer {token}"}
            for method in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
                status, _, body = self.fetch(server, method, "/", headers=headers)
                self.assertEqual(status, 405, (method, token))
                if method != "HEAD":  # HEAD answers carry no body by HTTP rule
                    self.assertIn("error", json.loads(body))
            status, _, _ = self.fetch(server, "POST", "/next", headers=headers)
            self.assertEqual(status, 405)
            status, _, _ = self.fetch(server, "POST", "/ui/next/app.js", headers=headers)
            self.assertEqual(status, 405)

    def test_options_on_ui_paths_is_405_even_as_a_preflight(self):
        origin = "https://dash.example.com"
        server = self.start_server(trivial_doc, allowed_origins=(origin,))
        headers = {"Origin": origin, "Access-Control-Request-Method": "GET"}
        for target in ("/", "/next", "/ui/api.js", "/ui/next/app.js", "/ui/config.json"):
            status, resp_headers, body = self.fetch(server, "OPTIONS", target, headers=headers)
            self.assertEqual(status, 405, target)
            self.assertNotIn("Access-Control-Allow-Methods", resp_headers)
            self.assertIn("error", json.loads(body))


class ShellExemption(WebCase):
    def test_assets_and_config_skip_auth_while_data_needs_it(self):
        server = self.start_server(
            trivial_doc,
            token_required=True,
            token_reader=lambda: "tok-1",
        )
        for target in ("/", "/next", "/ui/api.js", "/ui/next/app.js", "/ui/config.json"):
            status, _, _ = self.fetch(server, "GET", target)
            self.assertEqual(status, 200, target)
        status, _, body = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 401)
        self.assertEqual(json.loads(body), {"error": "unauthorized"})
        status, _, _ = self.fetch(
            server, "GET", "/v1/snapshot", headers={"Authorization": "Bearer tok-1"}
        )
        self.assertEqual(status, 200)


class JsonHardening(WebCase):
    def test_api_responses_carry_nosniff(self):
        server = self.start_server(trivial_doc)
        for target in ("/v1/version", "/v1/snapshot", "/v1/health", "/nope"):
            status, headers, _ = self.fetch(server, "GET", target)
            self.assertIn(status, (200, 404))
            self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff", target)


class DegradedUi(WebCase):
    def test_empty_asset_table_is_500_on_ui_routes_only(self):
        server = self.start_server(trivial_doc, web_files={})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            for target in ("/", "/next", "/ui/api.js", "/ui/next/app.js", "/ui/config.json"):
                status, _, body = self.fetch(server, "GET", target)
                self.assertEqual(status, 500, target)
                self.assertEqual(json.loads(body), {"error": serve.UI_UNAVAILABLE})
        # A missing dashboard must not send the operator to snapshot
        # debugging: the two generic bodies stay distinct.
        self.assertNotEqual(serve.UI_UNAVAILABLE, serve.UNAVAILABLE)
        self.assertIn("dashboard", err.getvalue())
        status, _, _ = self.fetch(server, "GET", "/v1/snapshot")
        self.assertEqual(status, 200)


class VersionContract(WebCase):
    def test_version_carries_the_numbers_the_shell_reads(self):
        server = self.start_server(trivial_doc)
        status, _, body = self.fetch(server, "GET", "/v1/version")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIsInstance(payload["api"], int)
        self.assertIsInstance(payload["schema_version"], int)


class SourceDiscipline(unittest.TestCase):
    def test_no_dangerous_sinks_or_external_references_in_js(self):
        for name in ("api.js", "fmt.js"):
            text = web_bytes(name).decode("utf-8")
            self.assertNotIn("innerHTML", text, name)
            self.assertNotIn("eval(", text, name)
            self.assertNotIn("document.write", text, name)
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)
        for name in ("agent.js", "app.js", "home.js", "words.js", "theme.js"):
            text = next_bytes(name).decode("utf-8")
            self.assertNotIn("innerHTML", text, name)
            self.assertNotIn("eval(", text, name)
            self.assertNotIn("document.write", text, name)
            # The SVG namespace names the XML dialect for element
            # creation only; no request ever uses it.
            text = text.replace("http://www.w3.org/2000/svg", "")
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)

    def test_no_inline_style_vector_in_js(self):
        # The shared STYLE_ATTR resolver: a plain "style=" substring
        # misses `style =` and `STYLE=` variants the next guard trips
        # on, so this guard routes through the same fact.
        for name in ("api.js", "fmt.js"):
            text = web_bytes(name).decode("utf-8")
            self.assertNotIn(".style", text, name)
            self.assertIsNone(STYLE_ATTR.search(text), name)
        for name in ("agent.js", "app.js", "home.js", "words.js", "theme.js", "index.html"):
            text = next_bytes(name).decode("utf-8")
            self.assertNotIn(".style", text, name)
            self.assertIsNone(STYLE_ATTR.search(text), name)

    def test_no_external_references_in_html_or_css(self):
        for name in ("index.html", "tokens.css", "components.css"):
            text = next_bytes(name).decode("utf-8")
            self.assertNotIn("http://", text, name)
            self.assertNotIn("https://", text, name)

    def test_shell_has_no_inline_code_or_handlers(self):
        text = next_bytes("index.html").decode("utf-8")
        scripts = re.findall(r"<script\b[^>]*>", text)
        self.assertEqual(len(scripts), 2)
        theme, app = scripts
        self.assertIn('src="/ui/next/theme.js"', theme)
        self.assertNotIn("type=", theme)
        self.assertIn('src="/ui/next/app.js"', app)
        self.assertIn('type="module"', app)
        self.assertNotIn("<style", text)
        self.assertIsNone(re.search(r"\son\w+\s*=", text))

    def test_only_the_token_and_theme_touch_storage(self):
        found = set()
        for text in (
            web_bytes("api.js").decode("utf-8"),
            web_bytes("fmt.js").decode("utf-8"),
            next_bytes("index.html").decode("utf-8"),
        ):
            found.update(re.findall(r"korapy\.[A-Za-z_]+", text))
        for name in ("agent.js", "app.js", "home.js", "words.js", "theme.js"):
            found.update(re.findall(r"korapy\.[A-Za-z_]+", next_bytes(name).decode("utf-8")))
        self.assertEqual(found, {"korapy.token", "korapy.theme"})

    def test_volatile_keys_match_the_server(self):
        text = web_bytes("fmt.js").decode("utf-8")
        # Parse the Set literal itself: collecting only the known
        # names would pass with an extra member sitting beside them.
        found = re.search(r"VOLATILE_KEYS = new Set\(\[([^\]]*)\]\)", text)
        self.assertIsNotNone(found)
        assert found is not None
        names = set(re.findall(r'"([^"]+)"', found.group(1)))
        self.assertEqual(names, set(serve.VOLATILE_KEYS))

    def test_dashboard_doc_names_every_volatile_key(self):
        # Ticket 1745: the fetching-discipline paragraph once named only
        # `now` and `read_at`, hiding `now_iso` from readers auditing the
        # strip set. Every member must appear in that paragraph.
        root = pathlib.Path(__file__).resolve().parents[1]
        text = (root / "docs" / "12-web-dashboard.md").read_text(encoding="utf-8")
        found = re.search(r"serve\.VOLATILE_KEYS.*?(?:\n\n|\Z)", text, re.DOTALL)
        self.assertIsNotNone(found)
        assert found is not None
        for key in sorted(serve.VOLATILE_KEYS):
            with self.subTest(key=key):
                self.assertIn(f"`{key}`", found.group(0))

    def test_poll_cadence_is_pinned(self):
        api = web_bytes("api.js").decode("utf-8")
        self.assertIn("export const POLL_MS = 5000;", api)
        self.assertIn("export const PEEK_POLL_MS = 3000;", api)

    def test_bundle_stays_small(self):
        # Ticket 856 deleted the old shell: the document, its assets
        # and the shared modules are all that ships. Caps pin the
        # trimmed total so growth needs a decision, not an accident.
        total = 0
        for name in SHARED_FILES:
            size = len(web_bytes(name))
            self.assertLessEqual(size, 32 * 1024, name)
            total += size
        for name in NEXT_FILES:
            size = len(next_bytes(name))
            self.assertLessEqual(size, 120 * 1024, name)
            total += size
        self.assertLessEqual(total, 260 * 1024)

    def test_fetch_maps_network_failure_to_the_failure_branch(self):
        text = web_bytes("api.js").decode("utf-8")
        self.assertIn("return { status: 0, data: null };", text)

    def test_token_key_has_a_single_resolver(self):
        api = web_bytes("api.js").decode("utf-8")
        self.assertIn('export const TOKEN_KEY = "korapy.token";', api)
        for name in NEXT_FILES:
            if not name.endswith(".js"):
                continue
            text = next_bytes(name).decode("utf-8")
            self.assertNotIn('"korapy.token"', text, name)

    def test_token_helpers_live_in_the_shared_module(self):
        api = web_bytes("api.js").decode("utf-8")
        self.assertIn("export function loadVersion(token)", api)
        self.assertIn('"/v1/version"', api)
        self.assertIn("export function saveToken(value)", api)
        self.assertIn("setItem(TOKEN_KEY", api)
        self.assertIn("export function forgetToken()", api)
        self.assertIn("removeItem(TOKEN_KEY", api)

    def test_shared_modules_touch_storage_only_through_token_key(self):
        # Exhaustive pin on the shared modules' own storage calls.
        # The literal scan in
        # test_only_the_token_and_theme_touch_storage catches a new
        # "korapy.*" literal, but a call through a computed key (or
        # another constant) has no such literal, and the next-shell
        # pin in test_web_next never reads this directory. Pin every
        # storage call site here instead of with assertIn, so a third
        # call (or a read, or one in fmt.js) fails closed. The pattern
        # covers both storage areas and any method name, with an empty
        # first argument so a keyless wipe is a recorded call rather
        # than an invisible one. The pin alone fails open on bracketed
        # access, so the guards below deny the shapes it cannot see,
        # mirroring test_only_theme_and_token_touch_storage.
        direct = {}
        for name in SHARED_FILES:
            text = web_bytes(name).decode("utf-8")
            for storage, method, arg in re.findall(
                r"((?:local|session)Storage)\.(\w+)\s*\(([^),]*)", text
            ):
                direct.setdefault(name, []).append((storage, method, arg.strip()))
            self.assertNotIn("sessionStorage", text, name)
            self.assertIsNone(re.search(r"\.clear\s*\(", text), name)
            self.assertIsNone(re.search(r"localStorage\s*\[", text), name)
            # Keep routing through shared_storage_remainder: an inline
            # broad "//..." strip here would hide a same-line
            # "http://..." localStorage use that the pin below keeps
            # visible.
            code = shared_storage_remainder(text)
            self.assertNotIn("localStorage", code, name)
        self.assertEqual(
            direct,
            {
                "api.js": [
                    ("localStorage", "setItem", "TOKEN_KEY"),
                    ("localStorage", "removeItem", "TOKEN_KEY"),
                ]
            },
        )

    def test_shared_storage_strip_keeps_same_line_url_use(self):
        # The shared-module catch-all runs the guard's full
        # strip-then-check sequence (not the strip helper alone): a
        # full-line comment goes, an allowed same-line "http://..."
        # setItem use is blanked as allowed, but a same-line
        # "http://..." use outside the allowed calls must survive so
        # the guard flags it. A broad "//..." strip would hide that
        # third line, so without this pin a later inline broad strip
        # at the guard keeps the suite green on current sources while
        # hiding such a line.
        prose = '//   localStorage key "korapy.token".\n'
        self.assertNotIn("localStorage", shared_storage_remainder(prose))
        allowed = 'const u = "http://example.com/x"; window.localStorage.setItem(TOKEN_KEY, "v");\n'
        self.assertNotIn("localStorage", shared_storage_remainder(allowed))
        tricky = 'const u = "http://example.com/x"; window.localStorage.length;\n'
        self.assertIn("localStorage", shared_storage_remainder(tricky))
        # The line is tricky because the old broad strip hides it.
        self.assertNotIn("localStorage", re.sub(r"//[^\n]*", "", tricky))


if __name__ == "__main__":
    unittest.main()
