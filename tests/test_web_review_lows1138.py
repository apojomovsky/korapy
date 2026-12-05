"""Ticket 1138: the review lows from #856 stay fixed in the new shell.

- A stale in-memory token must not shadow a later stored one: the
  kept-save path clears ``memoryToken`` (mirroring the forget path).
- Failure backoff is a single resolver in the shared module
  (``BACKOFF_MS``/``nextDelay``), and the shell schedules the next
  snapshot poll through it instead of a fixed ``setInterval``.
"""

import re
import unittest
from importlib import resources


def next_bytes(name):
    return resources.files("korapy").joinpath(f"web/next/{name}").read_bytes()


def web_bytes(name):
    return resources.files("korapy").joinpath(f"web/{name}").read_bytes()


class ReviewLows1138(unittest.TestCase):
    def test_kept_save_clears_the_memory_token(self):
        app = next_bytes("app.js").decode("utf-8")
        kept = app.find("const kept = saveToken(value);")
        self.assertGreater(kept, -1, "the save handler keeps the save result")
        window = app[kept : kept + 400]
        self.assertIn("memoryToken = null", window)
        self.assertIsNotNone(
            re.search(
                r"if\s*\(!kept\)\s*\{\s*memoryToken\s*=\s*value;\s*\}"
                r"\s*else\s*\{\s*memoryToken\s*=\s*null;\s*\}",
                app,
            ),
            "the kept-save path clears memoryToken, mirroring forget",
        )

    def test_backoff_has_a_single_resolver(self):
        api = web_bytes("api.js").decode("utf-8")
        self.assertIn("export const BACKOFF_MS = [POLL_MS, 15000, 30000, 60000];", api)
        self.assertIn("export function nextDelay(failures)", api)
        app = next_bytes("app.js").decode("utf-8")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\.\./api\.js"', app)
        self.assertTrue(imports, "app.js imports from ../api.js")
        self.assertIn("nextDelay", " ".join(imports))
        self.assertIsNone(re.search(r"(const|let|var)\s+BACKOFF_MS\s*=", app))
        self.assertIsNone(re.search(r"BACKOFF_MS\s*=\s*\[", app))

    def test_snapshot_poll_backs_off_on_consecutive_failures(self):
        app = next_bytes("app.js").decode("utf-8")
        self.assertIn("pollFailures", app)
        self.assertIn("nextDelay(pollFailures)", app)
        self.assertIn("window.setTimeout", app)
        self.assertIn("window.clearTimeout(pollTimer)", app)
        self.assertNotIn("window.setInterval(poll", app)

    def test_poll_loop_survives_a_render_throw(self):
        app = next_bytes("app.js").decode("utf-8")
        tick = app[app.find("async function pollTick()") :]
        tick = tick[: tick.find("\n}\n") + 3]
        self.assertIn("try {", tick)
        self.assertIn("finally {", tick)
        self.assertLess(tick.find("await poll()"), tick.find("finally {"))
        self.assertLess(tick.find("finally {"), tick.find("schedulePoll()"))

    def test_memory_token_keeps_its_priority(self):
        app = next_bytes("app.js").decode("utf-8")
        reader = app[app.find("function readToken()") :]
        reader = reader[: reader.find("\n}\n") + 3]
        self.assertLess(reader.find("memoryToken !== null"), reader.find("getItem(TOKEN_KEY)"))


if __name__ == "__main__":
    unittest.main()
