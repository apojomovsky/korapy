"""The shared setup helpers stay out of discovery and hold no tests."""

import fnmatch
import os
import unittest

from tests import support


class _Recorder:
    """The smallest `addCleanup` stand-in: records, then runs in reverse."""

    def __init__(self):
        self.cleanups = []

    def addCleanup(self, func, *args, **kwargs):
        self.cleanups.append((func, args, kwargs))

    def run_cleanups(self):
        for func, args, kwargs in reversed(self.cleanups):
            func(*args, **kwargs)


class SupportHelpers(unittest.TestCase):
    def test_tmp_dir_returns_a_prefixed_dir_and_cleans_it_up(self):
        rec = _Recorder()
        tmp = support.tmp_dir(rec, "korapy-support-probe-")
        self.assertTrue(os.path.isdir(tmp.name))
        self.assertIn("korapy-support-probe-", os.path.basename(tmp.name))
        rec.run_cleanups()
        self.assertFalse(os.path.exists(tmp.name))

    def test_tmp_dir_defaults_the_prefix(self):
        rec = _Recorder()
        tmp = support.tmp_dir(rec)
        try:
            self.assertTrue(os.path.isdir(tmp.name))
        finally:
            rec.run_cleanups()
        self.assertFalse(os.path.exists(tmp.name))

    def test_patch_env_sets_values_and_restores_them(self):
        saved = os.environ.get("KORAPY_SUPPORT_PROBE_OLD")
        os.environ["KORAPY_SUPPORT_PROBE_OLD"] = "before"
        os.environ.pop("KORAPY_SUPPORT_PROBE_NEW", None)
        rec = _Recorder()
        support.patch_env(
            rec,
            KORAPY_SUPPORT_PROBE_OLD="after",
            KORAPY_SUPPORT_PROBE_NEW="added",
        )
        try:
            self.assertEqual(os.environ["KORAPY_SUPPORT_PROBE_OLD"], "after")
            self.assertEqual(os.environ["KORAPY_SUPPORT_PROBE_NEW"], "added")
        finally:
            rec.run_cleanups()
        self.assertEqual(os.environ["KORAPY_SUPPORT_PROBE_OLD"], "before")
        self.assertNotIn("KORAPY_SUPPORT_PROBE_NEW", os.environ)
        if saved is None:
            del os.environ["KORAPY_SUPPORT_PROBE_OLD"]
        else:
            os.environ["KORAPY_SUPPORT_PROBE_OLD"] = saved

    def test_patch_env_with_no_values_still_cleans_up(self):
        rec = _Recorder()
        marker = "KORAPY_SUPPORT_PROBE_EMPTY"
        os.environ.pop(marker, None)
        support.patch_env(rec)
        os.environ[marker] = "leaked"
        rec.run_cleanups()
        self.assertNotIn(marker, os.environ)

    def test_support_module_is_not_collected_by_discovery(self):
        self.assertFalse(fnmatch.fnmatch(os.path.basename(support.__file__), "test*.py"))
        cases = [
            value
            for value in vars(support).values()
            if isinstance(value, type) and issubclass(value, unittest.TestCase)
        ]
        self.assertEqual(cases, [])


if __name__ == "__main__":
    unittest.main()
