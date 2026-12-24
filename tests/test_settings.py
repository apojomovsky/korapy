"""The layered settings resolver and `korapy config show`."""

import ast
import inspect
import io
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from korapy import cli, init, profiles, projects, settings

S = settings

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "korapy"


def resolve(**kw):
    kw.setdefault("env", {})
    return S.resolve(**kw)


class Layers(unittest.TestCase):
    def test_defaults_come_from_the_registry(self):
        r = resolve()
        self.assertEqual(r["agents.cap"], 1)
        self.assertEqual(r.values["agents.cap"].origin, S.DEFAULT)
        self.assertEqual(r["git.branch"], "{type}/{issue}-{slug}")

    def test_each_layer_beats_the_one_before(self):
        host = {"agents": {"cap": 2}}
        project = {"agents": {"cap": 3}, "repo": [{"name": "app", "agents": {"cap": 4}}]}
        env = {"KORAPY_AGENTS_CAP": "5"}
        cases = [
            ({"host": host}, 2, S.HOST),
            ({"host": host, "project": project}, 3, S.PROJECT),
            ({"host": host, "project": project, "repo": "app"}, 4, S.REPO),
            ({"host": host, "project": project, "repo": "app", "env": env}, 5, S.ENV),
            (
                {
                    "host": host,
                    "project": project,
                    "repo": "app",
                    "env": env,
                    "flags": {"agents.cap": 6},
                },
                6,
                S.FLAG,
            ),
        ]
        for kw, value, origin in cases:
            with self.subTest(origin=origin):
                item = resolve(**kw).values["agents.cap"]
                self.assertEqual((item.value, item.origin), (value, origin))

    def test_a_repo_entry_applies_only_to_its_repo(self):
        project = {"repo": [{"name": "app", "agents": {"cap": 4}}, {"name": "lib"}]}
        self.assertEqual(resolve(project=project, repo="app")["agents.cap"], 4)
        self.assertEqual(resolve(project=project, repo="lib")["agents.cap"], 1)
        self.assertEqual(resolve(project=project)["agents.cap"], 1)

    def test_env_values_are_parsed_by_type(self):
        r = resolve(env={"KORAPY_GIT_COMMITS_CONVENTIONAL": "no", "KORAPY_AGENTS_CAP": "3"})
        self.assertIs(r["git.commits.conventional"], False)
        self.assertEqual(r["agents.cap"], 3)

    def test_an_empty_env_value_counts_as_unset(self):
        self.assertEqual(
            resolve(env={"KORAPY_AGENTS_CAP": ""}).values["agents.cap"].origin, S.DEFAULT
        )

    def test_a_none_flag_counts_as_unset(self):
        self.assertEqual(resolve(flags={"agents.cap": None})["agents.cap"], 1)


class Limits(unittest.TestCase):
    def test_a_value_above_the_host_limit_is_clamped_and_marked(self):
        r = resolve(host={"limits": {"agents": {"cap": 3}}}, project={"agents": {"cap": 5}})
        item = r.values["agents.cap"]
        self.assertEqual((item.value, item.origin, item.clamped_from), (3, S.PROJECT, 5))

    def test_the_limit_holds_against_env_and_flags_too(self):
        host = {"limits": {"agents": {"cap": 2}}}
        self.assertEqual(resolve(host=host, env={"KORAPY_AGENTS_CAP": "9"})["agents.cap"], 2)
        self.assertEqual(resolve(host=host, flags={"agents.cap": 9})["agents.cap"], 2)

    def test_a_value_within_the_limit_is_untouched(self):
        item = resolve(
            host={"limits": {"agents": {"cap": 3}}}, project={"agents": {"cap": 2}}
        ).values["agents.cap"]
        self.assertEqual((item.value, item.clamped_from), (2, None))

    def test_a_limit_on_a_non_numeric_setting_is_an_error(self):
        with self.assertRaisesRegex(S.SettingsError, "not a numeric setting"):
            resolve(host={"limits": {"agents": {"runtime": "omp"}}})


class Errors(unittest.TestCase):
    def test_an_unknown_key_names_the_file_and_key(self):
        with self.assertRaisesRegex(S.SettingsError, r"korapy.toml: unknown setting 'agents.cpa'"):
            resolve(project={"agents": {"cpa": 2}})

    def test_a_removed_doctor_window_names_its_replacement(self):
        with self.assertRaisesRegex(S.SettingsError, r"was replaced by board\.claimed_max_age_s"):
            resolve(host={"doctor": {"worker_stalled_after_s": 1800}})

    def test_a_removed_doctor_window_in_the_env_names_its_replacement(self):
        with self.assertRaisesRegex(
            S.SettingsError, r"KORAPY_DOCTOR_WORKER_STALLED_AFTER_S.*board\.claimed_max_age_s"
        ):
            resolve(env={"KORAPY_DOCTOR_WORKER_STALLED_AFTER_S": "1800"})

    def test_a_wrong_type_is_an_error(self):
        for value in ("2", True, 2.0):
            with self.subTest(value=value), self.assertRaises(S.SettingsError):
                resolve(project={"agents": {"cap": value}})

    def test_bad_env_values_are_errors(self):
        for env in ({"KORAPY_AGENTS_CAP": "two"}, {"KORAPY_GIT_COMMITS_CONVENTIONAL": "maybe"}):
            with self.subTest(env=env), self.assertRaises(S.SettingsError):
                resolve(env=env)

    def test_repo_entries_are_validated(self):
        bad = [
            ({"repo": [{"agents": {"cap": 2}}]}, "needs a name"),
            ({"repo": [{"name": "a"}, {"name": "a"}]}, "appears twice"),
            ({"repo": {"name": "a"}}, "array of tables"),
        ]
        for project, message in bad:
            with self.subTest(message=message), self.assertRaisesRegex(S.SettingsError, message):
                resolve(project=project)

    def test_an_unknown_repo_is_an_error(self):
        with self.assertRaisesRegex(S.SettingsError, "no \\[\\[repo\\]\\] named 'x'"):
            resolve(project={"repo": [{"name": "app"}]}, repo="x")

    def test_repo_names_lists_entries_in_order(self):
        with tempfile.TemporaryDirectory(prefix="korapy-settings-") as root:
            with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "b"\n[[repo]]\nname = "a"\n')
            self.assertEqual(S.repo_names(root), ["b", "a"])

    def test_entry_names_uses_the_single_parse_in_order(self):
        table = {"repo": [{"name": "b"}, {"name": "a"}]}
        self.assertEqual(S.entry_names(table, "korapy.toml"), ["b", "a"])

    def test_repo_names_is_empty_without_root_or_file(self):
        self.assertEqual(S.repo_names(None), [])
        with tempfile.TemporaryDirectory(prefix="korapy-settings-") as root:
            self.assertEqual(S.repo_names(root), [])

    def test_repo_names_validates_like_resolve(self):
        with tempfile.TemporaryDirectory(prefix="korapy-settings-") as root:
            with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "a"\n[[repo]]\nname = "a"\n')
            with self.assertRaisesRegex(S.SettingsError, "appears twice"):
                S.repo_names(root)

    def test_repo_names_loads_provider_settings_first(self):
        # A fresh interpreter has only the natively registered settings;
        # repo_names must still accept a [[repo]] key another module owns.
        import subprocess
        import sys

        with tempfile.TemporaryDirectory(prefix="korapy-settings-") as root:
            with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "a"\nclone.path = "main"\n')
            repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0, '.');"
                    "from korapy import settings;"
                    "sys.stdout.write(','.join(settings.repo_names(sys.argv[1])))",
                    root,
                ],
                cwd=repo_root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout, "a")

    def test_a_setting_cannot_be_registered_twice_or_with_a_bad_default(self):
        with self.assertRaises(ValueError):
            S.register("agents.cap", int, 1, "again")
        with self.assertRaises(ValueError):
            S.register("x.y", int, "1", "bad default")
        self.assertNotIn("x.y", S.REGISTRY)


class Strictness(unittest.TestCase):
    def test_every_repo_entry_is_checked_not_only_the_selected_one(self):
        for entry in ({"name": "a", "bogus": 1}, {"name": "a", "agents": {"cap": "x"}}):
            with self.subTest(entry=entry), self.assertRaisesRegex(S.SettingsError, "repo"):
                resolve(project={"repo": [entry, {"name": "b"}]}, repo="b")

    def test_repo_errors_name_the_entry(self):
        with self.assertRaisesRegex(S.SettingsError, "number 2 needs a name"):
            resolve(project={"repo": [{"name": "a"}, {}]})
        with self.assertRaisesRegex(S.SettingsError, "'a' appears twice"):
            resolve(project={"repo": [{"name": "a"}, {"name": "a"}]})

    def test_a_key_set_twice_is_an_error(self):
        with self.assertRaisesRegex(S.SettingsError, "agents.cap is set twice"):
            resolve(project={"agents.cap": 3, "agents": {"cap": 5}})

    def test_an_empty_table_is_an_error(self):
        with self.assertRaisesRegex(S.SettingsError, "empty table"):
            resolve(project={"agents": {"cap": {}}})

    def test_env_ints_are_plain_digits(self):
        for raw in ("1_0", "\u0663", "+3", "0x3"):
            with self.subTest(raw=raw), self.assertRaises(S.SettingsError):
                resolve(env={"KORAPY_AGENTS_CAP": raw})
        self.assertEqual(resolve(env={"KORAPY_AGENTS_CAP": " 3 "})["agents.cap"], 3)

    def test_a_ceiling_must_not_be_negative(self):
        with self.assertRaisesRegex(S.SettingsError, "0 or more"):
            resolve(host={"limits": {"agents": {"cap": -1}}})


class Files(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.config = os.path.join(tmp.name, "config")
        os.makedirs(self.config)
        self.root = os.path.join(tmp.name, "ops")
        os.makedirs(os.path.join(self.root, "sub", "deeper"))

    def write(self, path, text):
        with open(path, "w") as handle:
            handle.write(text)

    def test_load_reads_both_files(self):
        self.write(os.path.join(self.config, "config.toml"), "[limits.agents]\ncap = 2\n")
        self.write(os.path.join(self.root, "korapy.toml"), "[agents]\ncap = 4\n")
        r = S.load(root=self.root, env={"KORAPY_CONFIG": self.config})
        self.assertEqual((r["agents.cap"], r.values["agents.cap"].clamped_from), (2, 4))

    def test_missing_files_mean_defaults(self):
        r = S.load(root=self.root, env={"KORAPY_CONFIG": self.config})
        self.assertEqual(r["agents.cap"], 1)

    def test_a_malformed_file_names_its_path(self):
        path = os.path.join(self.root, "korapy.toml")
        self.write(path, "[agents\n")
        with self.assertRaisesRegex(S.SettingsError, "korapy.toml"):
            S.load(root=self.root, env={"KORAPY_CONFIG": self.config})

    def test_a_file_that_is_not_utf8_is_a_settings_error(self):
        with open(os.path.join(self.root, "korapy.toml"), "wb") as handle:
            handle.write(b"[agents]\ncap = 2 # \xff\n")
        with self.assertRaisesRegex(S.SettingsError, "korapy.toml"):
            S.load(root=self.root, env={"KORAPY_CONFIG": self.config})

    def test_find_root_walks_up_to_the_nearest_korapy_toml(self):
        self.write(os.path.join(self.root, "korapy.toml"), "")
        self.assertEqual(S.find_root(os.path.join(self.root, "sub", "deeper")), self.root)
        self.assertIsNone(S.find_root(self.tmp))


class ConfigShow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        with open(os.path.join(self.root, "korapy.toml"), "w") as handle:
            handle.write('[agents]\ncap = 3\n\n[[repo]]\nname = "app"\n[repo.agents]\ncap = 2\n')
        env = mock.patch.dict(os.environ, {"KORAPY_CONFIG": os.path.join(tmp.name, "none")})
        env.start()
        self.addCleanup(env.stop)
        for setting in S.REGISTRY.values():
            os.environ.pop(setting.env, None)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["config", "show", "--root", self.root, *argv])
        return code, out.getvalue(), err.getvalue()

    def test_show_lists_every_setting(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("agents.cap = 3\n", out)
        self.assertEqual(len(out.splitlines()), len(S.REGISTRY))

    def test_origin_and_repo(self):
        code, out, _ = self.run_cli("--origin", "--repo", "app")
        self.assertEqual(code, 0)
        self.assertIn("agents.cap = 2  # repo\n", out)
        self.assertNotIn("agents.runtime", out)

    def test_a_settings_error_exits_4(self):
        code, _, err = self.run_cli("--repo", "nope")
        self.assertEqual(code, 4)
        self.assertIn("no [[repo]] named 'nope'", err)

    def test_a_root_without_korapy_toml_exits_4(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["config", "show", "--root", os.path.join(self.root, "typo")])
        self.assertEqual(code, 4)
        self.assertIn("no korapy.toml", err.getvalue())

    def test_repo_without_a_root_exits_4(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(err),
            mock.patch.object(S, "find_root", return_value=None),
        ):
            code = cli.main(["config", "show", "--repo", "app"])
        self.assertEqual(code, 4)
        self.assertIn("needs an ops root", err.getvalue())


class CoveringRepo(unittest.TestCase):
    """`covering_repo`: which `[[repo]]` entry covers a clone directory."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = os.path.realpath(tmp.name)
        self.ops = os.path.join(self.tmp, "ops")
        self.clone = os.path.join(self.tmp, "clone")
        # Nested, so a relative clone.path resolved against the working
        # directory lands somewhere else: only the ops root is correct.
        self.foreign = os.path.join(self.tmp, "elsewhere", "deep")
        os.makedirs(self.ops)
        os.makedirs(self.clone)
        os.makedirs(self.foreign)
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)

    def write_ops(self, text):
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_relative_clone_path_resolves_from_any_working_directory(self):
        self.write_ops('[[repo]]\nname = "app"\nclone.path = "../clone"\n')
        for cwd in (self.ops, self.clone, self.foreign):
            os.chdir(cwd)
            self.assertEqual(S.covering_repo(self.ops, self.clone), "app", cwd)

    def test_absolute_clone_path_matches_real_path(self):
        self.write_ops(f'[[repo]]\nname = "app"\nclone.path = "{self.clone}"\n')
        os.chdir(self.foreign)
        self.assertEqual(S.covering_repo(self.ops, self.clone), "app")

    def test_no_covering_entry_is_none(self):
        os.makedirs(os.path.join(self.tmp, "other"))
        self.write_ops('[[repo]]\nname = "app"\nclone.path = "../other"\n')
        os.chdir(self.foreign)
        self.assertIsNone(S.covering_repo(self.ops, self.clone))

    def test_missing_file_and_missing_root_are_none(self):
        os.chdir(self.foreign)
        self.assertIsNone(S.covering_repo(self.ops, self.clone))
        self.assertIsNone(S.covering_repo(None, self.clone))

    def test_subdirectory_is_not_covered(self):
        self.write_ops('[[repo]]\nname = "app"\nclone.path = "../clone"\n')
        os.chdir(self.foreign)
        self.assertIsNone(S.covering_repo(self.ops, os.path.join(self.clone, "sub")))

    def test_two_entries_sharing_a_clone_are_an_error(self):
        self.write_ops(
            '[[repo]]\nname = "a"\nclone.path = "../clone"\n'
            '[[repo]]\nname = "b"\nclone.path = "../clone"\n'
        )
        os.chdir(self.foreign)
        with self.assertRaisesRegex(S.SettingsError, "distinct clone.path"):
            S.covering_repo(self.ops, self.clone)

    def test_entry_without_clone_path_is_skipped(self):
        self.write_ops(
            '[[repo]]\nname = "plain"\n[[repo]]\nname = "app"\nclone.path = "../clone"\n'
        )
        os.chdir(self.foreign)
        self.assertEqual(S.covering_repo(self.ops, self.clone), "app")


class AbsClone(unittest.TestCase):
    """`settings.abs_clone`: the one relative clone-path resolver."""

    def test_relative_resolves_against_the_root(self):
        self.assertEqual(S.abs_clone("/ops", "main"), "/ops/main")

    def test_relative_dotdot_is_normalized(self):
        self.assertEqual(S.abs_clone("/ops", "sub/../main"), os.path.normpath("/ops/main"))

    def test_absolute_paths_are_normalized(self):
        self.assertEqual(S.abs_clone("/ops", "/abs/main"), "/abs/main")
        self.assertEqual(S.abs_clone("/ops", "/x/../y"), os.path.normpath("/y"))


class TomlScalar(unittest.TestCase):
    """The TOML scalar writer lives in one place: `settings.toml_scalar`.

    `init`, `profiles` and `projects` render through it, keeping no
    writer of their own, so the three files can never disagree on an
    escape.
    """

    def test_scalars_render_as_toml(self):
        self.assertEqual(settings.toml_scalar(True), "true")
        self.assertEqual(settings.toml_scalar(False), "false")
        self.assertEqual(settings.toml_scalar(3), "3")
        self.assertEqual(settings.toml_scalar("ready"), '"ready"')

    def test_strings_escape_like_basic_strings(self):
        self.assertEqual(settings.toml_scalar('say "hi"'), '"say \\"hi\\""')
        self.assertEqual(settings.toml_scalar("a\nb\tc\rd\\e"), '"a\\nb\\tc\\rd\\\\e"')

    def test_rendered_strings_parse_back(self):
        for value in ("plain", 'quoted "x"', "line\nbreak", "tab\there", "back\\slash", "héllo"):
            with self.subTest(value=value):
                self.assertEqual(tomllib.loads(f"k = {settings.toml_scalar(value)}")["k"], value)

    def test_non_scalars_raise(self):
        for value in (None, [], {}, (), 1.5):
            with self.subTest(value=value):
                with self.assertRaises(TypeError):
                    settings.toml_scalar(value)

    def test_all_renderers_use_the_shared_writer(self):
        self.assertFalse(hasattr(init, "_toml"))
        self.assertFalse(hasattr(profiles, "_toml_str"))
        self.assertFalse(hasattr(projects, "_toml_text"))
        self.assertIn("settings.toml_scalar", inspect.getsource(init))
        self.assertIn("settings.toml_scalar", inspect.getsource(profiles))
        self.assertIn("settings.toml_scalar", inspect.getsource(projects))


def _register_spans(tree, keys):
    """Line spans of every settings `register(...)` call in `tree`.

    One fact, one place: the register call declares a setting; it never
    counts as reading it, even across the multi-line calls the provider
    modules use. Both spellings count: `settings.register(...)` in the
    provider modules and bare `register(...)` in `settings.py` itself,
    where the name is already in scope. A bare call only counts when its
    key argument, positional or `key=`, names a registered key, so an
    unrelated `register(` never hides a reader.
    """
    spans = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "register"
            and isinstance(func.value, ast.Name)
            and func.value.id == "settings"
        ):
            spans.append((node.lineno, node.end_lineno))
        elif isinstance(func, ast.Name) and func.id == "register" and _declares_key(node, keys):
            spans.append((node.lineno, node.end_lineno))
    return spans


def _declares_key(node, keys):
    """Whether a bare `register(...)` call declares a registered key.

    The key arrives positionally today; the `key=` spelling counts too,
    so a keyword-form declaration never reads itself.
    """
    candidates = list(node.args[:1])
    candidates.extend(kw.value for kw in node.keywords if kw.arg == "key")
    return any(
        isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value in keys
        for arg in candidates
    )


def _read_parents(tree):
    """Map from node id to parent for every node in `tree`."""
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


#: Mapping methods that look a key up: the call spellings of a subscript.
KEY_ACCESSORS = ("get", "pop", "setdefault", "__getitem__")


def _is_registry(node):
    """Whether `node` names the settings registry, which holds metadata, not values."""
    return (isinstance(node, ast.Name) and node.id == "REGISTRY") or (
        isinstance(node, ast.Attribute) and node.attr == "REGISTRY"
    )


def _is_reader_literal(node, parents):
    """Whether a key literal or alias name `node` sits in a read position.

    Only a literal consumed as a lookup key (`resolved["a.key"]`), the
    key argument of a `KEY_ACCESSORS` call (`resolved.get("a.key", ...)`),
    or a return value counts: a key named in a `==`/`in` check, parked
    in a tuple/list/dict/set container, assigned to
    (`table["a.key"] = 1`), looked up in the registry's metadata
    (`REGISTRY["a.key"].default`), or passed to any other call (a
    display row, an error message) names the setting without reading
    its resolved value. The same test covers an alias load (`A_KEY`
    bound to the key): any other load position names the setting
    without reading it. A wrapper around the lookup is such a call:
    `find_unread_keys` says what to do for a key read only through one.
    """
    parent = parents.get(id(node))
    if isinstance(parent, ast.Subscript):
        return (
            parent.slice is node
            and isinstance(parent.ctx, ast.Load)
            and not _is_registry(parent.value)
        )
    if isinstance(parent, ast.keyword):
        call = parents.get(id(parent))
        in_key_slot = parent.arg == "key"
    else:
        call = parent
        in_key_slot = isinstance(call, ast.Call) and call.args[:1] == [node]
    if isinstance(call, ast.Call):
        func = call.func
        return (
            in_key_slot
            and isinstance(func, ast.Attribute)
            and func.attr in KEY_ACCESSORS
            and not _is_registry(func.value)
        )
    return isinstance(parent, ast.Return)


def _scopes(node, parents):
    """The ids of the scopes around `node`, innermost first, `None` for the module."""
    scopes = []
    parent = parents.get(id(node))
    while parent is not None:
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scopes.append(id(parent))
        parent = parents.get(id(parent))
    return [*scopes, None]


def _subscript_templates(tree):
    """f-string shapes used as subscripts, `{}` per interpolated part.

    A setting read through a dynamic key (`resolved[f"prompts.{role}"]`)
    leaves no quoted literal behind; the template `prompts.{}` still names
    the namespace it reads.
    """
    templates = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript):
            continue
        for sub in ast.walk(node.slice):
            if isinstance(sub, ast.JoinedStr):
                parts = []
                for value in sub.values:
                    if isinstance(value, ast.Constant) and isinstance(value.value, str):
                        parts.append(value.value)
                    else:
                        parts.append("{}")
                templates.add("".join(parts))
    return templates


def find_unread_keys(keys, root):
    """Registered keys with no reader under `root`, as a set.

    A key counts as read when its quoted literal appears in `src/korapy`
    outside its register call consumed as a lookup key (a subscript
    slice), the key argument of a mapping accessor (`KEY_ACCESSORS`), or
    a return value, or when an alias name bound to the key
    (`KEY = "a.key"`) is loaded in the same read positions within the
    function (or module) that binds it, or when a subscript f-string
    template covers its namespace. A literal or alias parked in a
    tuple/list/dict/set container, named in a `==`/`in` check or passed
    to any other call (`parse_duration(value, "a.key")`) does not count,
    and neither does a bare alias assignment with no load of the name.
    Comments and docstrings never match: only string constants, name
    loads, and subscript shapes are walked. The walk is a cheap gate,
    not a dataflow proof: a name rebound to another value in the same
    scope still counts for every key it was bound to there, and a
    lookup in any mapping but the registry itself counts.

    A key read only through a wrapper (`worker_setting(resolved,
    "a.key", default)`) is reported unread. That fails loudly and no key
    is in that position today; for one that is, read it directly
    somewhere or teach `_is_reader_literal` the wrapper.
    """
    wanted = set(keys)
    read = set()
    templates = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        spans = _register_spans(tree, wanted)
        parents = _read_parents(tree)

        def inside_register(node):
            return any(start <= node.lineno <= end for start, end in spans)

        aliases: dict[tuple[int | None, str], set[str]] = {}
        alias_values = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and not inside_register(node):
                value = node.value
                if (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and value.value in wanted
                    and not inside_register(value)
                ):
                    targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                    if targets:
                        scope = _scopes(node, parents)[0]
                        for target in targets:
                            aliases.setdefault((scope, target), set()).add(value.value)
                        alias_values.add((value.lineno, value.col_offset))
            elif isinstance(node, ast.AnnAssign) and not inside_register(node):
                value = node.value
                if (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and value.value in wanted
                    and not inside_register(value)
                ):
                    if isinstance(node.target, ast.Name):
                        scope = _scopes(node, parents)[0]
                        aliases.setdefault((scope, node.target.id), set()).add(value.value)
                        alias_values.add((value.lineno, value.col_offset))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in wanted
                and not inside_register(node)
            ):
                if (node.lineno, node.col_offset) not in alias_values:
                    if _is_reader_literal(node, parents):
                        read.add(node.value)
            elif (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and not inside_register(node)
                and _is_reader_literal(node, parents)
            ):
                for scope in _scopes(node, parents):
                    if (scope, node.id) in aliases:
                        read.update(aliases[scope, node.id])
                        break
        templates.update(_subscript_templates(tree))
    for key in wanted - read:
        for template in templates:
            if not template.endswith("{}"):
                continue
            prefix = template[:-2]
            rest = key[len(prefix) :] if key.startswith(prefix) else None
            if rest is not None and rest and "." not in rest:
                read.add(key)
                break
    return wanted - read


class SettingReaders(unittest.TestCase):
    """Every registered setting has a reader outside its register call.

    The registry owns the names and `docs/configuration.md` documents
    them, but neither proves anyone reads them: an operator tuning a
    no-op setting hears nothing. This walks the source instead, and fails
    naming the unread key.
    """

    #: Keys with no reader yet. Each entry names the ticket that removes
    #: it: wiring a reader or removing the setting deletes the entry.
    #: Entries whose keys gain readers are deleted, not kept: a stale
    #: entry would silently excuse the key if its reader were ever removed.
    ALLOWLIST = {}

    def test_every_registered_setting_has_a_reader_or_an_entry(self):
        settings._load_providers()
        unread = find_unread_keys(set(settings.REGISTRY), SRC_ROOT)
        self.assertEqual(unread - set(self.ALLOWLIST), set())
        self.assertEqual(set(self.ALLOWLIST) - unread, set())

    def test_a_new_unread_key_lands_in_the_failing_set(self):
        # End to end, against the real registry and tree: registering one
        # more unread key must surface it in the set the main check fails
        # on, not just in a fixture walk.
        settings._load_providers()
        settings.register("test.unread_probe", str, "", "probe key with no reader")
        try:
            unread = find_unread_keys(set(settings.REGISTRY), SRC_ROOT)
        finally:
            del settings.REGISTRY["test.unread_probe"]
        self.assertIn("test.unread_probe", unread - set(self.ALLOWLIST))

    def test_every_allowlist_entry_is_still_registered(self):
        settings._load_providers()
        self.assertEqual(set(self.ALLOWLIST) - set(settings.REGISTRY), set())


class SettingReaderWalk(unittest.TestCase):
    """The walk itself, over fixture trees: what counts as a reader."""

    def write_tree(self, tmp, files):
        root = Path(tmp) / "src"
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return root

    def find(self, files, keys):
        with tempfile.TemporaryDirectory(prefix="korapy-readers-") as tmp:
            return find_unread_keys(set(keys), self.write_tree(tmp, files))

    def test_a_key_with_no_reader_is_unread(self):
        files = {"a.py": 'settings.register("a.key", str, "", "help")\n'}
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_direct_subscript_read_counts(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'value = resolved["a.key"]\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), set())

    def test_the_register_call_itself_never_counts(self):
        files = {
            "a.py": (
                "settings.register(\n"
                '    "a.key",\n'
                "    int,\n"
                "    3,\n"
                '    "cap (0 means none; use (1) for one)",\n'
                ")\n"
            ),
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_an_alias_constant_counts(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'A_KEY = "a.key"\nvalue = resolved[A_KEY]\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), set())

    def test_a_dead_alias_constant_does_not_count(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'A_KEY = "a.key"\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_an_alias_in_an_equality_check_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'A_KEY = "a.key"\nif key == A_KEY:\n    pass\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_an_alias_in_a_tuple_container_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'A_KEY = "a.key"\nKNOWN = (A_KEY,)\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_an_alias_with_a_read_and_a_non_read_load_counts(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'A_KEY = "a.key"\nKNOWN = (A_KEY,)\nvalue = resolved[A_KEY]\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), set())

    def test_a_dynamic_namespace_read_covers_its_keys(self):
        files = {
            "a.py": 'settings.register("a.one", str, "", "help")\n',
            "b.py": 'value = resolved[f"a.{name}"]\n',
        }
        self.assertEqual(self.find(files, ["a.one"]), set())

    def test_a_bare_f_string_template_does_not_count(self):
        files = {
            "a.py": 'settings.register("a.key", int, 1, "help")\n',
            "b.py": 'if f"a.{key}" in REGISTRY:\n    pass\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_key_in_a_tuple_container_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'KNOWN_KEYS = ("a.key",)\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_key_in_a_dict_container_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'KNOWN_DEFAULTS = {"a.key": 1}\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_key_in_an_equality_check_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'if key == "a.key":\n    pass\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_key_in_a_membership_check_is_unread(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'if "a.key" in resolved:\n    pass\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_bare_register_call_never_counts(self):
        files = {
            "a.py": ('register(\n    "a.key",\n    str,\n    "",\n    "help",\n)\n'),
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_a_keyword_register_call_never_counts(self):
        files = {
            "a.py": ('register(key="a.key", type=str, default="", help="help")\n'),
        }
        self.assertEqual(self.find(files, ["a.key"]), {"a.key"})

    def test_an_unrelated_bare_register_call_hides_nothing(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'register("other", str, "", "help")\nvalue = resolved["a.key"]\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), set())

    def reads(self, line):
        """Whether `line` alone counts as a reader of `a.key`."""
        return self.find({"b.py": line + "\n"}, ["a.key"]) == set()

    def test_an_accessor_key_argument_counts(self):
        for method in KEY_ACCESSORS:
            for line in (
                f'value = resolved.{method}("a.key")',
                f'value = resolved.{method}("a.key", 1)',
                f'value = resolved.{method}(key="a.key")',
                f'A_KEY = "a.key"\nvalue = resolved.{method}(A_KEY)',
            ):
                with self.subTest(line=line):
                    self.assertTrue(self.reads(line))

    def test_a_non_accessor_call_argument_is_unread(self):
        for line in (
            'rows = max_time_rows("a.key", value)',
            'seconds = parse_duration(value, "a.key")',
            'seconds = accounts.parse_duration(value, "a.key")',
            'value = render(key="a.key")',
            'A_KEY = "a.key"\nseconds = parse_duration(value, A_KEY)',
        ):
            with self.subTest(line=line):
                self.assertFalse(self.reads(line))

    def test_an_accessor_fallback_argument_is_unread(self):
        for line in (
            'value = resolved.get("other", "a.key")',
            'value = resolved.get("other", default="a.key")',
        ):
            with self.subTest(line=line):
                self.assertFalse(self.reads(line))

    def test_a_subscript_write_is_unread(self):
        for line in ('table["a.key"] = 1', 'del table["a.key"]'):
            with self.subTest(line=line):
                self.assertFalse(self.reads(line))

    def test_a_registry_metadata_lookup_is_unread(self):
        for line in (
            'value = settings.REGISTRY["a.key"].default',
            'value = REGISTRY["a.key"].default',
            'value = settings.REGISTRY.get("a.key")',
        ):
            with self.subTest(line=line):
                self.assertFalse(self.reads(line))

    def test_an_alias_counts_only_in_the_scope_that_binds_it(self):
        bind = 'def bind():\n    key = "a.key"\n'
        self.assertFalse(self.reads(bind + "def other(key):\n    return table[key]"))
        self.assertTrue(self.reads(bind + "    return resolved[key]"))
        self.assertTrue(self.reads(bind + "    return lambda: resolved[key]"))
        self.assertTrue(self.reads('KEY = "a.key"\ndef read():\n    return resolved[KEY]'))

    def test_a_returned_literal_counts(self):
        files = {
            "a.py": 'settings.register("a.key", str, "", "help")\n',
            "b.py": 'def key():\n    return "a.key"\n',
        }
        self.assertEqual(self.find(files, ["a.key"]), set())


#: The path facts with one resolver each: the host config file and the
#: ops root's file. Every reader goes through `host_config_path` /
#: `project_path`, so a later change to either derivation updates every
#: namer at once instead of leaving a stale copy behind.
PATH_FACT_CONSTS = ("PROJECT_FILE", "HOST_CONFIG_NAME")
PATH_FACT_HELPERS = ("host_config_path", "project_path")


def _join_const_lines(tree):
    """Linenos of `os.path.join` calls naming a path-fact constant."""
    lines = []
    for node in ast.walk(tree):
        func = getattr(node, "func", None)
        if not (
            isinstance(node, ast.Call)
            and isinstance(func, ast.Attribute)
            and func.attr == "join"
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
        ):
            continue
        if any(
            isinstance(child, ast.Attribute) and child.attr in PATH_FACT_CONSTS
            for child in ast.walk(node)
        ):
            lines.append(node.lineno)
    return lines


def path_fact_offenders(root):
    """Files re-deriving the path facts with inline joins.

    `{name: [lineno]}` for every `os.path.join` naming
    `PROJECT_FILE`/`HOST_CONFIG_NAME` outside the helpers that own
    those facts, where `name` is the path relative to `root`
    (subpackages included). A bare constant (a default name, a
    message word) is not a join and never counts. Files under the
    top-level `templates/` fixture tree are project scaffolding,
    not korapy's own readers, and never count.
    """
    offenders = {}
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if rel.parts[0] == "templates":
            continue
        name = rel.as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owned = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in PATH_FACT_HELPERS:
                    owned.update(
                        child.lineno for child in ast.walk(node) if isinstance(child, ast.Call)
                    )
        lines = [line for line in _join_const_lines(tree) if line not in owned]
        if lines:
            offenders[name] = lines
    return offenders


class PathFactResolvers(unittest.TestCase):
    """Both path facts resolve through one helper each, nowhere else.

    The review of the backfill snapshot fix found the helpers'
    docstrings claiming what the tree did not yet hold: inline joins
    across other modules re-derived the same two paths with nothing
    pinning the copies together. This fails naming every stale copy.
    """

    def test_no_inline_join_rederives_the_path_facts(self):
        self.assertEqual(path_fact_offenders(SRC_ROOT), {})


class PathFactWalk(unittest.TestCase):
    """The walk itself, over fixture trees: what counts as a copy."""

    def find(self, files):
        with tempfile.TemporaryDirectory(prefix="korapy-path-facts-") as tmp:
            root = Path(tmp)
            for name, text in files.items():
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text, encoding="utf-8")
            return path_fact_offenders(root)

    def test_a_helper_definition_is_owned(self):
        files = {
            "settings.py": (
                "def project_path(root):\n    return os.path.join(root, PROJECT_FILE)\n"
            ),
        }
        self.assertEqual(self.find(files), {})

    def test_an_inline_project_join_is_an_offender(self):
        files = {
            "a.py": "where = os.path.join(root, settings.PROJECT_FILE)\n",
        }
        self.assertEqual(self.find(files), {"a.py": [1]})

    def test_an_inline_host_join_is_an_offender(self):
        files = {
            "a.py": ("where = os.path.join(paths.config_dir(), settings.HOST_CONFIG_NAME)\n"),
        }
        self.assertEqual(self.find(files), {"a.py": [1]})

    def test_a_bare_constant_is_not_a_join(self):
        files = {
            "a.py": (
                "project_name = settings.PROJECT_FILE\n"
                'print(f"no {settings.PROJECT_FILE} in --root")\n'
            ),
        }
        self.assertEqual(self.find(files), {})

    def test_a_nested_subpackage_join_is_an_offender(self):
        files = {
            "pkg/a.py": "where = os.path.join(root, settings.PROJECT_FILE)\n",
        }
        self.assertEqual(self.find(files), {"pkg/a.py": [1]})

    def test_a_nested_helper_definition_is_owned(self):
        files = {
            "pkg/settings.py": (
                "def project_path(root):\n    return os.path.join(root, PROJECT_FILE)\n"
            ),
        }
        self.assertEqual(self.find(files), {})

    def test_a_templates_fixture_join_is_not_an_offender(self):
        files = {
            "templates/scaffold/a.py": ("where = os.path.join(root, settings.PROJECT_FILE)\n"),
        }
        self.assertEqual(self.find(files), {})

    def test_a_nested_templates_join_is_an_offender(self):
        files = {
            "pkg/templates/a.py": ("where = os.path.join(root, settings.PROJECT_FILE)\n"),
        }
        self.assertEqual(self.find(files), {"pkg/templates/a.py": [1]})

    def test_same_basename_offenders_in_two_dirs_both_count(self):
        files = {
            "a.py": "where = os.path.join(root, settings.PROJECT_FILE)\n",
            "pkg/a.py": "where = os.path.join(root, settings.PROJECT_FILE)\n",
        }
        self.assertEqual(self.find(files), {"a.py": [1], "pkg/a.py": [1]})


class ResolveRoot(unittest.TestCase):
    """One helper for the `--root` flag both CLIs share.

    The review of the toast-ops-root fix found the validation plus
    upward-search pair copied across `answercli` and `cli`, each able
    to drift on its own. This pins the single copy.
    """

    def make_root(self, tmp):
        root = os.path.join(tmp, "ops")
        os.mkdir(root)
        with open(os.path.join(root, settings.PROJECT_FILE), "w", encoding="utf-8"):
            pass
        return root

    def test_an_explicit_root_with_a_project_file_wins(self):
        with tempfile.TemporaryDirectory(prefix="korapy-resolve-root-") as tmp:
            root = self.make_root(tmp)
            self.assertEqual(settings.resolve_root(root), root)

    def test_an_explicit_root_without_a_project_file_is_usage(self):
        with tempfile.TemporaryDirectory(prefix="korapy-resolve-root-") as tmp:
            with self.assertRaises(settings.SettingsError) as ctx:
                settings.resolve_root(tmp)
            self.assertIn("--root", str(ctx.exception))
            self.assertIn(settings.PROJECT_FILE, str(ctx.exception))

    def test_no_flag_searches_upward_from_the_working_directory(self):
        with tempfile.TemporaryDirectory(prefix="korapy-resolve-root-") as tmp:
            root = self.make_root(tmp)
            here = os.getcwd()
            os.chdir(root)
            self.addCleanup(os.chdir, here)
            self.assertEqual(settings.resolve_root(None), root)

    def test_no_flag_and_no_project_file_upward_is_none(self):
        with tempfile.TemporaryDirectory(prefix="korapy-resolve-root-") as tmp:
            here = os.getcwd()
            os.chdir(tmp)
            self.addCleanup(os.chdir, here)
            self.assertIsNone(settings.resolve_root(None))


if __name__ == "__main__":
    unittest.main()
