"""The suite runs under an isolated HOME, XDG roots and git config.

`tests/__init__.py` points HOME and the XDG base dirs at per-run dirs
under the suite temp root and writes a minimal global gitconfig there,
so no test can read the user's real sessions, git identity, hooks or
signing setup (AGENTS.md: no test touches the outside world).
"""

import os
import shutil
import subprocess
import tempfile
import unittest

import tests
from korapy.gitenv import clean_env

#: The environment roots the suite must keep inside its temp root.
ISOLATED_ROOTS = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "XDG_CACHE_HOME",
)

#: Exactly what `git config --global --list` must report in the suite.
MINIMAL_GLOBAL_CONFIG = sorted(
    [
        "init.defaultbranch=master",
        "user.email=suite@korapy.invalid",
        "user.name=korapy suite",
    ]
)


class SuiteHome(unittest.TestCase):
    def test_home_and_xdg_roots_lie_under_the_suite_temp_root(self):
        root = tests.SUITE_TMP_ROOT
        for var in ISOLATED_ROOTS:
            with self.subTest(var=var):
                value = os.environ.get(var, "")
                self.assertTrue(os.path.isabs(value), var)
                self.assertEqual(value, os.path.normpath(value), var)
                self.assertTrue(
                    value == root or value.startswith(root + os.sep),
                    f"{var}={value!r} escapes the suite temp root {root!r}",
                )

    def test_tilde_expansion_stays_inside_the_suite_root(self):
        from korapy.runtimes import muse

        root = tests.SUITE_TMP_ROOT
        for path in (os.path.expanduser("~"), muse.sessions_root()):
            with self.subTest(path=path):
                self.assertTrue(
                    path == root or path.startswith(root + os.sep),
                    f"{path!r} escapes the suite temp root {root!r}",
                )

    def test_the_system_git_config_is_ignored(self):
        self.assertEqual(os.environ.get("GIT_CONFIG_NOSYSTEM"), "1")

    @unittest.skipUnless(shutil.which("git"), "git not on PATH")
    def test_the_system_git_config_is_ignored_on_the_clean_env_path(self):
        # Fixture git calls run under clean_env(), so the flag must
        # survive it: without it, /etc/gitconfig rejoins the lookup.
        env = clean_env()
        self.assertEqual(env.get("GIT_CONFIG_NOSYSTEM"), "1")
        with tempfile.TemporaryDirectory() as outside:
            proc = subprocess.run(
                ["git", "config", "--list"],
                cwd=outside,
                capture_output=True,
                text=True,
                check=False,
                env=env,
            )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(proc.stdout.splitlines()), MINIMAL_GLOBAL_CONFIG)

    def test_no_competing_global_gitconfig_override(self):
        for var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
            with self.subTest(var=var):
                self.assertNotIn(var, sorted(os.environ))

    def test_the_global_gitconfig_lives_in_the_suite_home(self):
        self.assertTrue(os.path.isfile(os.path.join(os.environ["HOME"], ".gitconfig")))

    @unittest.skipUnless(shutil.which("git"), "git not on PATH")
    def test_global_git_config_is_only_the_minimal_suite_file(self):
        proc = subprocess.run(
            ["git", "config", "--global", "--list"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(proc.stdout.splitlines()), MINIMAL_GLOBAL_CONFIG)


if __name__ == "__main__":
    unittest.main()
