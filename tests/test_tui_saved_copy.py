"""The TUI saved copy location and its doctor row (ticket 1522).

The TUI writes one saved snapshot per server address under the user's
cache directory. The directory and file names resolve through
`korapy.paths` (never built at the call site), and `korapy doctor`
checks the directory and file modes the same way the `state-dir`
owner-only rule does.
"""

import os
import stat
import tempfile
import unittest

from korapy import doctor
from korapy import paths


class SavedCopyPaths(unittest.TestCase):
    def test_saved_copy_dir_lives_under_the_cache_dir(self):
        env = {"KORAPY_CACHE": "/o/cache"}
        self.assertEqual(paths.tui_saved_copy_dir(env), "/o/cache/tui")

    def test_saved_copy_dir_follows_xdg_cache(self):
        env = {"XDG_CACHE_HOME": "/x/cache"}
        self.assertEqual(
            paths.tui_saved_copy_dir(env),
            os.path.join("/x/cache", "korapy", "tui"),
        )

    def test_saved_copy_path_is_one_file_per_address(self):
        env = {"KORAPY_CACHE": "/o/cache"}
        first = paths.tui_saved_copy_path("127.0.0.1:8420", env)
        second = paths.tui_saved_copy_path("127.0.0.1:8421", env)
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith(paths.tui_saved_copy_dir(env) + os.sep))
        self.assertTrue(first.endswith(".json"))

    def test_saved_copy_path_never_leaves_its_dir(self):
        env = {"KORAPY_CACHE": "/o/cache"}
        for addr in ("127.0.0.1:8420", "[::1]:8420", "localhost:8420", "../evil:1"):
            path = paths.tui_saved_copy_path(addr, env)
            self.assertTrue(
                os.path.realpath(path).startswith(
                    os.path.realpath(paths.tui_saved_copy_dir(env)) + os.sep
                )
                or os.path.dirname(path) == paths.tui_saved_copy_dir(env),
                f"{addr} escapes the saved-copy dir: {path}",
            )

    def test_an_empty_address_is_a_configuration_error(self):
        with self.assertRaises(paths.PathError):
            paths.tui_saved_copy_path("", {"KORAPY_CACHE": "/o/cache"})


class SavedCopyDoctor(unittest.TestCase):
    def _env(self, root):
        cache = os.path.join(root, "cache")
        return {"KORAPY_CACHE": cache}, cache

    def test_a_missing_saved_copy_dir_passes(self):
        root = tempfile.mkdtemp(prefix="korapy-saved-copy-")
        env, _ = self._env(root)
        self.assertIsNone(doctor.check_tui_saved_copy(env))

    def test_a_fresh_dir_is_owner_only(self):
        root = tempfile.mkdtemp(prefix="korapy-saved-copy-")
        env, cache = self._env(root)
        self.assertIsNone(doctor.check_tui_saved_copy(env))
        target = paths.tui_saved_copy_dir(env)
        os.makedirs(target, exist_ok=True)
        os.chmod(target, 0o700)
        mode = stat.S_IMODE(os.stat(target).st_mode)
        self.assertEqual(oct(mode), oct(0o700))
        self.assertIsNone(doctor.check_tui_saved_copy(env))

    def test_a_group_writable_saved_copy_dir_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-saved-copy-")
        env, _ = self._env(root)
        target = paths.tui_saved_copy_dir(env)
        os.makedirs(target)
        os.chmod(target, 0o775)
        error = doctor.check_tui_saved_copy(env)
        self.assertIsNotNone(error)
        self.assertIn(target, error or "")

    def test_a_group_writable_saved_copy_file_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-saved-copy-")
        env, _ = self._env(root)
        target = paths.tui_saved_copy_dir(env)
        os.makedirs(target)
        os.chmod(target, 0o700)
        saved = paths.tui_saved_copy_path("127.0.0.1:8420", env)
        with open(saved, "w", encoding="utf-8") as handle:
            handle.write("{}")
        os.chmod(saved, 0o664)
        error = doctor.check_tui_saved_copy(env)
        self.assertIsNotNone(error)
        self.assertIn(saved, error or "")

    def test_an_owner_only_saved_copy_passes(self):
        root = tempfile.mkdtemp(prefix="korapy-saved-copy-")
        env, _ = self._env(root)
        target = paths.tui_saved_copy_dir(env)
        os.makedirs(target)
        os.chmod(target, 0o700)
        saved = paths.tui_saved_copy_path("127.0.0.1:8420", env)
        with open(saved, "w", encoding="utf-8") as handle:
            handle.write("{}")
        os.chmod(saved, 0o600)
        self.assertIsNone(doctor.check_tui_saved_copy(env))


if __name__ == "__main__":
    unittest.main()
