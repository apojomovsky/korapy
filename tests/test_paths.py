"""Directory resolvers and atomic writes."""

import inspect
import json
import os
import tempfile
import unittest

from korapy import paths
from korapy import projects
from korapy import registry
from korapy import units
from korapy.github import readcache
from tests import support

HOME = os.path.expanduser("~")


class NameGrammar(unittest.TestCase):
    """The name grammar lives in one place: `paths.REPO_NAME`.

    Unit prefixes, well-formed unit names, ticket dirs, project
    names, registry names and cache-key parts all build from it, so
    one edit changes every reader and no second literal can drift.
    The role-session shape reads through `prompts`, which owns the
    role vocabulary above this bottom layer.
    """

    def test_prefix_is_the_shared_pattern(self):
        self.assertIs(units._PREFIX, paths.REPO_NAME)

    def test_cache_key_parts_share_the_grammar(self):
        self.assertIs(readcache._SAFE_PART, paths.REPO_NAME)

    def test_plain_names_are_the_shared_pattern(self):
        self.assertIs(projects._NAME, paths.REPO_NAME)
        self.assertIs(registry._NAME, paths.REPO_NAME)

    def test_compound_patterns_build_from_the_shared_grammar(self):
        for pattern in (
            units._WELL_FORMED,
            units._TAIL,
            paths._TICKET_DIR_RE,
        ):
            with self.subTest(pattern=pattern.pattern):
                self.assertIn(paths.REPO_NAME.pattern, pattern.pattern)

    def test_the_grammar_literal_appears_only_once(self):
        literal = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
        sources = "".join(
            inspect.getsource(module) for module in (paths, units, projects, registry, readcache)
        )
        self.assertEqual(sources.count(literal), 1)


class Resolvers(unittest.TestCase):
    def test_defaults_follow_xdg_when_nothing_is_set(self):
        env = {}
        self.assertEqual(paths.state_dir(env), os.path.join(HOME, ".local/state/korapy"))
        self.assertEqual(paths.config_dir(env), os.path.join(HOME, ".config/korapy"))
        self.assertEqual(paths.cache_dir(env), os.path.join(HOME, ".cache/korapy"))
        self.assertEqual(
            paths.sessions_dir(env), os.path.join(HOME, ".local/state/korapy/sessions")
        )

    def test_xdg_variables_move_the_defaults(self):
        env = {
            "XDG_STATE_HOME": "/x/state",
            "XDG_CONFIG_HOME": "/x/config",
            "XDG_CACHE_HOME": "/x/cache",
        }
        self.assertEqual(paths.state_dir(env), "/x/state/korapy")
        self.assertEqual(paths.config_dir(env), "/x/config/korapy")
        self.assertEqual(paths.cache_dir(env), "/x/cache/korapy")
        self.assertEqual(paths.sessions_dir(env), "/x/state/korapy/sessions")

    def test_a_relative_xdg_value_is_ignored(self):
        env = {"XDG_STATE_HOME": "relative/state"}
        self.assertEqual(paths.state_dir(env), os.path.join(HOME, ".local/state/korapy"))

    def test_overrides_win_and_are_used_as_given(self):
        env = {
            "XDG_STATE_HOME": "/x/state",
            "XDG_CONFIG_HOME": "/x/config",
            "XDG_CACHE_HOME": "/x/cache",
            "KORAPY_STATE": "/o/state",
            "KORAPY_CONFIG": "/o/config",
            "KORAPY_CACHE": "/o/cache",
        }
        self.assertEqual(paths.state_dir(env), "/o/state")
        self.assertEqual(paths.config_dir(env), "/o/config")
        self.assertEqual(paths.cache_dir(env), "/o/cache")

    def test_sessions_follow_the_state_override(self):
        self.assertEqual(paths.sessions_dir({"KORAPY_STATE": "/o/state"}), "/o/state/sessions")

    def test_the_sessions_override_wins_over_the_state_dir(self):
        env = {"KORAPY_STATE": "/o/state", "KORAPY_SESSIONS": "/o/sessions"}
        self.assertEqual(paths.sessions_dir(env), "/o/sessions")

    def test_a_tilde_override_expands(self):
        self.assertEqual(paths.state_dir({"KORAPY_STATE": "~/s"}), os.path.join(HOME, "s"))

    def test_a_relative_override_is_a_configuration_error(self):
        for name, fn in (
            ("KORAPY_STATE", paths.state_dir),
            ("KORAPY_CONFIG", paths.config_dir),
            ("KORAPY_CACHE", paths.cache_dir),
            ("KORAPY_SESSIONS", paths.sessions_dir),
        ):
            with self.subTest(name), self.assertRaises(paths.PathError):
                fn({name: "relative/dir"})

    def test_relative_xdg_config_and_cache_are_ignored(self):
        env = {"XDG_CONFIG_HOME": "rel/config", "XDG_CACHE_HOME": "rel/cache"}
        self.assertEqual(paths.config_dir(env), os.path.join(HOME, ".config/korapy"))
        self.assertEqual(paths.cache_dir(env), os.path.join(HOME, ".cache/korapy"))

    def test_the_sessions_override_wins_over_xdg_state(self):
        env = {"XDG_STATE_HOME": "/x/state", "KORAPY_SESSIONS": "/o/sessions"}
        self.assertEqual(paths.sessions_dir(env), "/o/sessions")

    def test_a_relative_state_override_fails_sessions_too_and_names_it(self):
        with self.assertRaisesRegex(paths.PathError, "KORAPY_STATE"):
            paths.sessions_dir({"KORAPY_STATE": "relative/state"})

    def test_an_empty_override_counts_as_unset(self):
        env = {"KORAPY_STATE": "", "KORAPY_SESSIONS": ""}
        self.assertEqual(paths.state_dir(env), os.path.join(HOME, ".local/state/korapy"))
        self.assertEqual(
            paths.sessions_dir(env), os.path.join(HOME, ".local/state/korapy/sessions")
        )

    def test_results_are_normalized(self):
        self.assertEqual(paths.state_dir({"KORAPY_STATE": "/o/state/"}), "/o/state")
        self.assertEqual(paths.state_dir({"KORAPY_STATE": "/o/../o/state"}), "/o/state")
        self.assertEqual(paths.sessions_dir({"KORAPY_SESSIONS": "/o/s//x/"}), "/o/s/x")
        self.assertEqual(paths.config_dir({"XDG_CONFIG_HOME": "/x/./config/"}), "/x/config/korapy")

    def test_the_suite_never_resolves_the_real_dirs(self):
        # tests/__init__.py points these at scratch dirs for the whole run.
        for fn in (
            paths.state_dir,
            paths.config_dir,
            paths.sessions_dir,
            paths.cache_dir,
            paths.github_cache_dir,
        ):
            with self.subTest(fn.__name__):
                self.assertFalse(fn().startswith(os.path.join(HOME, ".")), fn())

    def test_the_github_cache_dir_lives_under_the_cache_dir(self):
        self.assertEqual(paths.github_cache_dir({}), os.path.join(paths.cache_dir({}), "github"))
        env = {"KORAPY_CACHE": "/o/cache"}
        self.assertEqual(paths.github_cache_dir(env), "/o/cache/github")
        self.assertEqual(
            paths.github_cache_dir({"KORAPY_CACHE": "/o/../o/cache"}), "/o/cache/github"
        )


class RoleSessions(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-sessions-"))
        self.root = os.path.join(self.tmp, "sessions")
        os.makedirs(self.root)

    def ticket(self, repo="lib", number=5):
        return paths.ticket_session_dir(repo, number, root=self.root)

    def test_role_session_dir_names_role_and_generation(self):
        self.assertEqual(
            paths.role_session_dir("lib", 5, "worker", 0, root=self.root),
            os.path.join(self.ticket(), "worker-0"),
        )
        self.assertEqual(
            paths.role_session_dir("lib", 5, "reviewer", 12, root=self.root),
            os.path.join(self.ticket(), "reviewer-12"),
        )

    def test_role_session_dir_refuses_a_bad_role_or_generation(self):
        for role, gen in (("", 0), ("a/b", 0), ("worker", -1), ("worker", True)):
            with self.subTest(role=role, gen=gen), self.assertRaises(paths.PathError):
                paths.role_session_dir("lib", 5, role, gen, root=self.root)


class BuildCaches(unittest.TestCase):
    """The per-worktree build-cache resolvers: one root, one shape."""

    def test_project_cache_dir_scopes_ticket_dirs(self):
        root = os.path.join("cache")
        self.assertEqual(paths.project_cache_dir("acme", root=root), os.path.join(root, "acme"))
        with self.assertRaises(paths.PathError):
            paths.project_cache_dir("../evil", root=root)

    def test_build_cache_root_lives_beside_scratch(self):
        root = os.path.join("cache")
        self.assertEqual(
            paths.worktree_build_cache_root("acme", root=root),
            os.path.join(root, "acme", "builds"),
        )

    def test_build_cache_path_renders_the_token_one_way(self):
        root = os.path.join("cache")
        self.assertEqual(
            paths.worktree_build_cache_path("acme", "1102-slug", root=root),
            os.path.join(root, "acme", "builds", "build-1102-slug"),
        )
        self.assertEqual(paths.parse_worktree_token("1102-slug"), 1102)
        self.assertIsNone(paths.parse_worktree_token("shared-cache"))
        self.assertIsNone(paths.parse_worktree_token("no-number-here"))
        with self.assertRaises(paths.PathError):
            paths.worktree_build_cache_path("acme", "shared-cache", root=root)

    def test_ticket_scratch_and_build_cache_share_the_project_root(self):
        base = os.path.join(os.path.sep, "cache")
        env = {"KORAPY_CACHE": base}
        project = paths.project_cache_dir("acme", env=env)
        scratch = paths.ticket_scratch_dir("acme", 1102, env=env)
        cache = paths.worktree_build_cache_path("acme", "1102-slug", env=env)
        self.assertEqual(project, os.path.join(base, "acme"))
        self.assertTrue(scratch.startswith(project + os.sep))
        self.assertTrue(cache.startswith(project + os.sep))


class HostLedgerPath(unittest.TestCase):
    def test_default_follows_xdg_state(self):
        self.assertEqual(
            paths.host_ledger_path({}),
            os.path.join(HOME, ".local/state/korapy/host-resources.json"),
        )

    def test_xdg_state_home_moves_it(self):
        self.assertEqual(
            paths.host_ledger_path({"XDG_STATE_HOME": "/x/state"}),
            "/x/state/korapy/host-resources.json",
        )

    def test_a_relative_xdg_value_is_ignored(self):
        self.assertEqual(
            paths.host_ledger_path({"XDG_STATE_HOME": "relative/state"}),
            os.path.join(HOME, ".local/state/korapy/host-resources.json"),
        )

    def test_korapy_state_never_moves_the_shared_ledger(self):
        for env in (
            {"KORAPY_STATE": "/o/state"},
            {"XDG_STATE_HOME": "/x/state", "KORAPY_STATE": "/o/state"},
            {"XDG_STATE_HOME": "relative/state", "KORAPY_STATE": "/o/state"},
        ):
            with self.subTest(env=env):
                self.assertNotIn("/o/state", paths.host_ledger_path(env))

    def test_the_ledger_dir_agrees_with_the_unoverridden_state_dir(self):
        for env in (
            {},
            {"XDG_STATE_HOME": "/x/state"},
            {"XDG_STATE_HOME": "relative/state"},
            {"KORAPY_STATE": "/o/state"},
            {"XDG_STATE_HOME": "/x/state", "KORAPY_STATE": "/o/state"},
        ):
            with self.subTest(env=env):
                base_env = {k: v for k, v in env.items() if k != "KORAPY_STATE"}
                self.assertEqual(
                    os.path.dirname(paths.host_ledger_path(env)),
                    paths.state_dir(base_env),
                )

    def test_host_ledger_filename_has_one_resolver(self):
        root = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "korapy"
        )
        hits = []
        for name in sorted(os.listdir(root)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                if "host-resources.json" in handle.read():
                    hits.append(name)
        self.assertEqual(hits, ["paths.py"])

    def test_results_are_normalized(self):
        self.assertEqual(
            paths.host_ledger_path({"XDG_STATE_HOME": "/x/./state/"}),
            "/x/state/korapy/host-resources.json",
        )


class AtomicWrite(unittest.TestCase):
    def test_replace_is_all_or_nothing_with_no_litter(self):
        tmp = support.tmp_dir(self)
        target = os.path.join(tmp.name, "state.json")
        paths.atomic_write_text(target, '{"a": 1}')
        paths.atomic_write_text(target, '{"a": 2}')
        with open(target) as f:
            self.assertEqual(json.load(f), {"a": 2})
        self.assertEqual(os.listdir(tmp.name), ["state.json"])

    def test_failed_write_cleans_its_temp_and_raises(self):
        tmp = support.tmp_dir(self)
        with self.assertRaises(OSError):
            paths.atomic_write_text(os.path.join(tmp.name, "missing", "s.json"), "{}")
        self.assertEqual(os.listdir(tmp.name), [])


class DirModes(unittest.TestCase):
    def test_ensure_dir_creates_owner_only(self):
        tmp = support.tmp_dir(self)
        target = os.path.join(tmp.name, "nested", "state")
        paths.ensure_dir(target)
        self.assertEqual(oct(os.stat(target).st_mode & 0o777), oct(paths.DIR_MODE))
        self.assertEqual(paths.DIR_MODE, 0o700)

    def test_ensure_dir_secures_new_parents_under_a_permissive_umask(self):
        tmp = support.tmp_dir(self)
        target = os.path.join(tmp.name, "state", "projects", "blue", "coord")
        old = os.umask(0o022)
        try:
            paths.ensure_dir(target)
        finally:
            os.umask(old)
        for part in ("state", os.path.join("state", "projects")):
            mode = os.stat(os.path.join(tmp.name, part)).st_mode & 0o777
            self.assertEqual(oct(mode), oct(0o700), part)
        self.assertEqual(os.stat(target).st_mode & 0o777, 0o700)

    def test_ensure_dir_leaves_an_existing_parent_alone(self):
        tmp = support.tmp_dir(self)
        parent = os.path.join(tmp.name, "state")
        os.mkdir(parent, 0o755)
        os.chmod(parent, 0o755)
        paths.ensure_dir(os.path.join(parent, "projects", "blue"))
        self.assertEqual(os.stat(parent).st_mode & 0o777, 0o755)

    def test_file_mode_is_owner_only(self):
        self.assertEqual(paths.FILE_MODE, 0o600)

    def test_writability_check_reads_group_and_world_bits(self):
        tmp = support.tmp_dir(self)
        owned = os.path.join(tmp.name, "owned")
        shared = os.path.join(tmp.name, "shared")
        os.mkdir(owned, 0o700)
        os.mkdir(shared, 0o700)
        os.chmod(shared, 0o775)
        self.assertFalse(paths.is_group_or_world_writable(owned))
        self.assertTrue(paths.is_group_or_world_writable(shared))

    def test_writability_check_fails_closed_on_stat_error(self):
        tmp = support.tmp_dir(self)
        self.assertTrue(paths.is_group_or_world_writable(os.path.join(tmp.name, "gone")))


class Cli(unittest.TestCase):
    def test_a_bad_override_exits_4(self):
        import io
        from contextlib import redirect_stderr
        from unittest import mock

        from korapy import cli

        def boom(args):
            raise paths.PathError("KORAPY_STATE='x' must be an absolute path")

        err = io.StringIO()
        with mock.patch.object(cli, "cmd_deps", boom), redirect_stderr(err):
            self.assertEqual(cli.main(["deps"]), 4)
        self.assertIn("must be an absolute path", err.getvalue())

    def _run(self, argv):
        import io
        from contextlib import redirect_stdout

        from korapy import cli

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_paths_prints_each_resolver(self):
        code, out = self._run(["paths"])
        self.assertEqual(code, 0)
        want = "".join(
            f"{name} = {getattr(paths, name + '_dir')()}\n"
            for name in ("state", "config", "cache", "sessions")
        )
        self.assertEqual(out, want)

    def test_paths_one_name_honours_the_override(self):
        from unittest import mock

        tmp = support.tmp_dir(self)
        target = os.path.join(tmp.name, "nested", "cache")
        with mock.patch.dict(os.environ, {"KORAPY_CACHE": target}):
            code, out = self._run(["paths", "cache"])
            self.assertEqual((code, out), (0, target + "\n"))
            self.assertFalse(os.path.exists(target))
            code, out = self._run(["paths", "cache", "--mkdir"])
        self.assertEqual((code, out), (0, target + "\n"))
        self.assertTrue(os.path.isdir(target))

    def test_each_name_prints_its_own_resolver(self):
        from unittest import mock

        tmp = support.tmp_dir(self)
        env = {
            "KORAPY_STATE": os.path.join(tmp.name, "s"),
            "KORAPY_CONFIG": os.path.join(tmp.name, "c"),
            "KORAPY_CACHE": os.path.join(tmp.name, "k"),
            "KORAPY_SESSIONS": "",
        }
        with mock.patch.dict(os.environ, env):
            for name, want in (
                ("state", env["KORAPY_STATE"]),
                ("config", env["KORAPY_CONFIG"]),
                ("cache", env["KORAPY_CACHE"]),
                ("sessions", os.path.join(env["KORAPY_STATE"], "sessions")),
            ):
                self.assertEqual(self._run(["paths", name]), (0, want + "\n"), name)
            own = os.path.join(tmp.name, "own")
            with mock.patch.dict(os.environ, {"KORAPY_SESSIONS": own}):
                self.assertEqual(self._run(["paths", "sessions"]), (0, own + "\n"))
            code, _ = self._run(["paths", "--mkdir"])
        self.assertEqual(code, 0)
        for name in ("s", "c", "k", os.path.join("s", "sessions")):
            self.assertTrue(os.path.isdir(os.path.join(tmp.name, name)), name)

    def test_a_relative_override_through_paths_exits_4(self):
        import io
        from contextlib import redirect_stderr
        from unittest import mock

        err = io.StringIO()
        with mock.patch.dict(os.environ, {"KORAPY_CACHE": "rel/cache"}), redirect_stderr(err):
            self.assertEqual(self._run(["paths", "cache"]), (4, ""))
        self.assertIn("KORAPY_CACHE", err.getvalue())

    def test_a_directory_that_cannot_be_made_exits_4(self):
        import io
        from contextlib import redirect_stderr
        from unittest import mock

        tmp = support.tmp_dir(self)
        blocker = os.path.join(tmp.name, "file")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("x")
        err = io.StringIO()
        target = os.path.join(blocker, "cache")
        with mock.patch.dict(os.environ, {"KORAPY_CACHE": target}), redirect_stderr(err):
            self.assertEqual(self._run(["paths", "cache", "--mkdir"]), (4, ""))
        self.assertIn("cannot create", err.getvalue())

    def test_an_unknown_name_is_a_usage_error(self):
        import io
        from contextlib import redirect_stderr

        with redirect_stderr(io.StringIO()):
            self.assertEqual(self._run(["paths", "bogus"])[0], 4)

    def test_agents_md_drafts_pr_bodies_through_the_resolver(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, "AGENTS.md"), encoding="utf-8") as handle:
            text = handle.read()
        self.assertIn(
            'dir=$(uv run --locked korapy paths cache --mkdir) && body=$(mktemp "$dir/pr-', text
        )
        self.assertNotIn("XDG_CACHE_HOME", text)


if __name__ == "__main__":
    unittest.main()
