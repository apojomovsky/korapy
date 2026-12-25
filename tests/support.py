"""Shared setup helpers for the test suite.

This module is not collected as a test: its name misses the `test*.py`
discovery pattern and it defines no `TestCase`. It holds the two setup
shapes the suite repeats: a temporary directory cleaned up with the
test, and `os.environ` patches stopped with the test.
"""

import os
import tempfile
from unittest import mock

#: The prefix when a call site used a bare `TemporaryDirectory()`.
DEFAULT_PREFIX = "korapy-test-"


def tmp_dir(test, prefix=DEFAULT_PREFIX):
    """A temp dir cleaned up with `test`; returns the `TemporaryDirectory`."""
    tmp = tempfile.TemporaryDirectory(prefix=prefix)
    test.addCleanup(tmp.cleanup)
    return tmp


def patch_env(test, **vals):
    """Patch `os.environ` with `vals` for `test`; returns the patcher."""
    patcher = mock.patch.dict(os.environ, vals)
    patcher.start()
    test.addCleanup(patcher.stop)
    return patcher


def env_diff(got, want):
    """The sorted names whose values differ between two environments.

    Names only, so a failing assert on it prints no value. `None` reads
    as an empty environment.
    """
    got, want = got or {}, want or {}
    return sorted(name for name in {*got, *want} if got.get(name) != want.get(name))
