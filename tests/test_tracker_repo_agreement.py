"""One tracker-repo resolver: the three readers agree.

`docs/16-tracker-repo-resolver.md`, option 1: `syncli.tracker_repo`
is the one helper answering which tracker repo a `[[repo]]` entry
feeds. `boarddoctor.sites_from_settings` and `doctor._repo_site`
delegate to it instead of guessing, so all three agree whether
`tracker.repo` is set or not. Fakes only: no network, no real clones.
"""

import ast
import os
import pathlib
import tempfile
import unittest

from korapy import boarddoctor, doctor, settings, syncli
from tests import support
from tests.test_init import FakeGit
from tests.test_tracker import FakeTracker

URL = "https://github.com/acme/demo.git"
REPO = "acme/demo"

BOARD_TOML = """\
[[repo]]
name = "demo"
clone.path = "clone"
[repo.tracker]
variant = "board"
[repo.board]
project_owner = "example"
project_number = 3
"""


def write_ops(root, body=BOARD_TOML):
    os.makedirs(os.path.join(root, "clone"), exist_ok=True)
    with open(os.path.join(root, "korapy.toml"), "w", encoding="utf-8") as handle:
        handle.write(body)
    return os.path.join(root, "clone")


def config_env():
    return {"KORAPY_CONFIG": tempfile.mkdtemp(prefix="korapy-tracker-repo-")}


def fake_tracker():
    return FakeTracker(labels=[(REPO, ["Priority"])])


class Agreement(unittest.TestCase):
    def test_all_three_agree_without_an_explicit_repo(self):
        tmp = support.tmp_dir(self, "korapy-tracker-agree-")
        root = tmp.name
        clone = write_ops(root)
        env = config_env()

        resolved = settings.load(root, repo="demo", env=env)
        repo, problem = syncli.tracker_repo(
            root, "demo", resolved, FakeGit(root=clone, origin_url=URL)
        )
        self.assertIsNone(problem)
        self.assertEqual(repo, REPO)

        sites, error = boarddoctor.sites_from_settings(
            root, env=env, git=FakeGit(root=clone, origin_url=URL)
        )
        self.assertIsNone(error)
        self.assertEqual([site.repo for site in sites], [REPO])

        site = doctor._repo_site(
            root,
            "demo",
            git=FakeGit(root=clone, origin_url=URL),
            tracker_factory={REPO: fake_tracker()}.__getitem__,
        )
        self.assertEqual(site.tracker_repo, REPO)

    def test_explicit_repo_agrees_and_makes_no_git_call(self):
        tmp = support.tmp_dir(self, "korapy-tracker-explicit-")
        root = tmp.name
        clone = write_ops(
            root,
            BOARD_TOML.replace(
                '[repo.tracker]\nvariant = "board"',
                '[repo.tracker]\nrepo = "acme/other"\nvariant = "board"',
            ),
        )
        env = config_env()

        def no_git(args, cwd):
            self.fail(f"no git call for an explicit tracker.repo: {args}")

        resolved = settings.load(root, repo="demo", env=env)
        repo, problem = syncli.tracker_repo(root, "demo", resolved, no_git)
        self.assertIsNone(problem)
        self.assertEqual(repo, "acme/other")

        sites, error = boarddoctor.sites_from_settings(root, env=env, git=no_git)
        self.assertIsNone(error)
        self.assertEqual([site.repo for site in sites], ["acme/other"])

        git = FakeGit(root=clone, origin_url=URL)
        site = doctor._repo_site(
            root,
            "demo",
            git=git,
            tracker_factory={"acme/other": fake_tracker()}.__getitem__,
        )
        self.assertEqual(site.tracker_repo, "acme/other")
        get_url = [call for call in git.calls if call[0] == ["remote", "get-url", "origin"]]
        self.assertEqual(len(get_url), 1)

    def test_single_read_origin_parameter_agrees_without_a_second_spawn(self):
        tmp = support.tmp_dir(self, "korapy-tracker-origin-")
        root = tmp.name
        write_ops(root)
        env = config_env()
        resolved = settings.load(root, repo="demo", env=env)

        def no_git(args, cwd):
            self.fail(f"origin= must not spawn git: {args}")

        repo, problem = syncli.tracker_repo(root, "demo", resolved, no_git, origin=URL)
        self.assertIsNone(problem)
        self.assertEqual(repo, REPO)


class Unresolvable(unittest.TestCase):
    def check(self, body, git):
        tmp = support.tmp_dir(self, "korapy-tracker-bad-")
        root = tmp.name
        write_ops(root, body)
        env = config_env()
        resolved = settings.load(root, repo="demo", env=env)
        repo, problem = syncli.tracker_repo(root, "demo", resolved, git)
        self.assertIsNone(repo)
        self.assertIsNotNone(problem)
        assert problem is not None
        self.assertIn("demo", problem)
        return root, env, problem

    def test_no_clone_path(self):
        body = BOARD_TOML.replace('clone.path = "clone"\n', "")

        def no_git(args, cwd):
            self.fail(f"no git call without a clone.path: {args}")

        root, env, problem = self.check(body, no_git)
        sites, error = boarddoctor.sites_from_settings(root, env=env, git=FakeGit(root=root))
        self.assertEqual(sites, [])
        self.assertIsNotNone(error)
        self.assertIn("demo", error or "")
        site = doctor._repo_site(
            root, "demo", git=FakeGit(root=root), tracker_factory={}.__getitem__
        )
        self.assertIsNone(site.tracker_repo)
        self.assertIsNotNone(site.cause)
        self.assertIn("demo", site.cause or "")
        with self.assertRaises(settings.SettingsError):
            syncli.root_short_map(root, FakeGit(root=root))

    def test_git_failure(self):
        root, env, problem = self.check(BOARD_TOML, FakeGit(root="unset"))
        self.assertIn("origin", problem)
        sites, error = boarddoctor.sites_from_settings(root, env=env, git=FakeGit(root=root))
        self.assertEqual(sites, [])
        self.assertIsNotNone(error)
        self.assertIn("demo", error or "")
        site = doctor._repo_site(
            root, "demo", git=FakeGit(root=root), tracker_factory={}.__getitem__
        )
        self.assertIsNone(site.tracker_repo)
        self.assertIsNotNone(site.cause)

    def test_non_github_origin(self):
        clone = None

        def make_git(root):
            return FakeGit(root=root, origin_url="/srv/repos/demo")

        tmp = support.tmp_dir(self, "korapy-tracker-nongh-")
        root = tmp.name
        clone = write_ops(root)
        env = config_env()
        resolved = settings.load(root, repo="demo", env=env)
        repo, problem = syncli.tracker_repo(root, "demo", resolved, make_git(root))
        self.assertIsNone(repo)
        self.assertIn("demo", problem or "")
        sites, error = boarddoctor.sites_from_settings(root, env=env, git=make_git(root))
        self.assertEqual(sites, [])
        self.assertIsNotNone(error)
        site = doctor._repo_site(root, "demo", git=make_git(root), tracker_factory={}.__getitem__)
        self.assertEqual(site.origin, "/srv/repos/demo")
        self.assertIsNone(site.tracker_repo)
        self.assertIsNotNone(site.cause)
        self.assertIn("demo", site.cause or "")

    def test_malformed_explicit_repo(self):
        body = BOARD_TOML.replace(
            '[repo.tracker]\nvariant = "board"',
            '[repo.tracker]\nrepo = "not-a-repo"\nvariant = "board"',
        )

        def no_git(args, cwd):
            self.fail(f"a malformed explicit value never reaches git: {args}")

        root, env, problem = self.check(body, no_git)
        self.assertIn("owner/name", problem)
        sites, error = boarddoctor.sites_from_settings(root, env=env, git=no_git)
        self.assertEqual(sites, [])
        self.assertIsNotNone(error)
        self.assertIn("owner/name", error or "")
        site = doctor._repo_site(
            root, "demo", git=FakeGit(root=root), tracker_factory={}.__getitem__
        )
        self.assertIsNone(site.tracker_repo)
        self.assertIsNotNone(site.cause)
        self.assertIn("owner/name", site.cause or "")


#: Mapping reads that take a fallback as their second argument. The
#: mutating pair counts: `pop` and `setdefault` read the key too.
DEFAULTING_READS = ("get", "pop", "setdefault")

#: Every method spelling of a mapping read.
METHOD_READS = (*DEFAULTING_READS, "__getitem__")


def _is_tracker_repo_const(node):
    """Whether `node` is the `"tracker.repo"` string constant."""
    return isinstance(node, ast.Constant) and node.value == "tracker.repo"


def _is_none(node):
    """Whether `node` is the `None` constant."""
    return isinstance(node, ast.Constant) and node.value is None


def _node_reads_tracker_repo(node):
    """Whether one node itself reads `tracker.repo` outside the helper.

    Subscripts (`resolved["tracker.repo"]`) and `METHOD_READS` calls
    (`.get`, `.pop`, `.setdefault`, `__getitem__`) carrying the key in
    key position (positionally as in `resolved.get("tracker.repo")`, or
    as a `key`-named keyword value as in
    `resolved.get(key="tracker.repo")`) alike: any of these
    spellings re-introduces a second resolver, including the explicit
    dunder call (`resolved.__getitem__("tracker.repo")`). Only those
    methods count, so an unrelated call merely mentioning the string (as in `label(mode="tracker.repo")`) still
    passes. Only the first positional argument is the key, so a
    literal sitting in a later slot (as in
    `resolved.get("other", "tracker.repo")`) is a fallback value, not
    a key read, and only a `key`-named keyword is the key, so a
    literal in any other keyword (as in
    `resolved.get(key="other", default="tracker.repo")`) is a fallback
    value too. The comparison is on the parsed constant, so single-
    and double-quoted spellings agree.
    """
    if isinstance(node, ast.Subscript):
        return any(_is_tracker_repo_const(part) for part in ast.walk(node.slice))
    if isinstance(node, ast.Call):
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in METHOD_READS):
            return False
        return (bool(node.args) and _is_tracker_repo_const(node.args[0])) or any(
            keyword.arg == "key" and _is_tracker_repo_const(keyword.value)
            for keyword in node.keywords
        )
    return False


def _operand_reads_tracker_repo(value):
    """Whether an expression reads `tracker.repo`, however nested.

    The read may hide inside a call argument, a binary operation, or
    any other wrapping expression (`label(resolved["tracker.repo"])`,
    `resolved.get(key="tracker.repo")` passed through a helper), so the
    whole subtree is searched instead of only its top node. Used for
    `or` operands and ternary branches alike.
    """
    return any(_node_reads_tracker_repo(child) for child in ast.walk(value))


def _is_tracker_repo_read_with_default(node):
    """Whether `node` is `.get("tracker.repo", fallback)`, or its `pop`/`setdefault` twin.

    The default-argument fallback needs no `or`: the fallback default
    already re-introduces a second resolver, so it is flagged wherever
    it appears. The key may arrive positionally or as a `key`-named
    keyword (the way `_operand_reads_tracker_repo` already treats `or`
    values): only a call carrying the key beside a fallback counts, so
    a bare keyword read with no default still passes. Only a
    `key`-named keyword is the key, so any other keyword (as in
    `get(key="other", default="tracker.repo")`) is a fallback like the
    positional twin, which passes when the key slot holds another key.
    A `None` fallback is not a second resolver, so it passes too.
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr in DEFAULTING_READS):
        return False
    if node.args:
        if not _is_tracker_repo_const(node.args[0]):
            return False
        fallbacks = list(node.args[1:])
        fallbacks.extend(keyword.value for keyword in node.keywords)
        return any(not _is_none(fallback) for fallback in fallbacks)
    keyed = [
        keyword
        for keyword in node.keywords
        if keyword.arg == "key" and _is_tracker_repo_const(keyword.value)
    ]
    if not keyed:
        return False
    rest = [
        keyword.value
        for keyword in node.keywords
        if not (keyword.arg == "key" and _is_tracker_repo_const(keyword.value))
    ]
    return any(not _is_none(value) for value in rest)


def _or_offenders(tree, name):
    """`["{name}:{lineno}"]` for every `or` fallback re-reading `tracker.repo`."""
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.BoolOp) or not isinstance(node.op, ast.Or):
            continue
        if any(_operand_reads_tracker_repo(value) for value in node.values):
            offenders.append(f"{name}:{node.lineno}")
    return offenders


def _default_offenders(tree, name):
    """`["{name}:{lineno}"]` for every defaulting read with a fallback."""
    return [
        f"{name}:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _is_tracker_repo_read_with_default(node)
    ]


def _ternary_offenders(tree, name):
    """`["{name}:{lineno}"]` for every ternary re-reading `tracker.repo`.

    `resolved["tracker.repo"] if cond else fallback` reads the key with
    a fallback outside the helper, the same second resolver an `or`
    fallback would be. Any of the three parts counts, so a read in the
    `else` branch (`fallback if cond else resolved["tracker.repo"]`) or
    in the condition (`x if resolved.get("tracker.repo") else fallback`)
    is flagged too; reads nested inside any part count the way `or`
    operands already search the whole subtree.
    """
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.IfExp):
            continue
        parts = (node.body, node.test, node.orelse)
        if any(_operand_reads_tracker_repo(part) for part in parts):
            offenders.append(f"{name}:{node.lineno}")
    return offenders


def _scan_offenders(root):
    """`["{relative path}:{lineno}"]` for every file:line with a `tracker.repo` fallback.

    Every file under `root` (including subpackages), so a fallback
    hiding in `github/` or `web/` cannot pass the gate by nesting.

    Will-not-cover: a statement-level `if` re-reading the key with a
    fallback in the other branch (as in `if resolved.get("tracker.repo")`
    selecting one assignment in the body and another in the `else`) is
    not flagged. Tracking branch-to-assignment flow is a new design, so
    only expression-level fallbacks (`or`, read defaults, ternaries)
    are covered.

    One line overlapping two spellings (a `.get` default inside an `or`
    or a ternary) reports once: the gate checks emptiness, and the scan
    keeps a one-entry-per-file-line contract, so two distinct fallbacks
    sharing one line collapse to a single entry.
    """
    root = pathlib.Path(root)
    offenders = []
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_or_offenders(tree, name))
        offenders.extend(_default_offenders(tree, name))
        offenders.extend(_ternary_offenders(tree, name))
    return list(dict.fromkeys(offenders))


class ResolverGuard(unittest.TestCase):
    def test_no_tracker_repo_or_fallback_outside_the_helper(self):
        root = pathlib.Path(__file__).resolve().parents[1] / "src" / "korapy"
        self.assertEqual(_scan_offenders(root), [])

    def test_scan_covers_subpackages(self):
        tmp = support.tmp_dir(self, "korapy-tracker-guard-")
        pkg = os.path.join(tmp.name, "sub")
        os.makedirs(pkg)
        with open(os.path.join(pkg, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved.get("tracker.repo", name)\n')
        with open(os.path.join(tmp.name, "top.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved["tracker.repo"]\n')
        self.assertEqual(_scan_offenders(tmp.name), ["sub/mod.py:1"])

    def test_or_with_subscript_fallback_is_flagged(self):
        tree = ast.parse('repo = resolved["tracker.repo"] or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_get_call_fallback_is_flagged(self):
        tree = ast.parse('repo = resolved.get("tracker.repo") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_getitem_call_fallback_is_flagged(self):
        tree = ast.parse('repo = resolved.__getitem__("tracker.repo") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_nested_getitem_call_fallback_is_flagged(self):
        tree = ast.parse('repo = label(resolved.__getitem__("tracker.repo")) or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_nested_subscript_fallback_is_flagged(self):
        tree = ast.parse('repo = label(resolved["tracker.repo"]) or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_nested_get_call_fallback_is_flagged(self):
        tree = ast.parse('repo = label(resolved.get("tracker.repo")) or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_nested_keyword_get_fallback_is_flagged(self):
        tree = ast.parse('repo = label(resolved.get(key="tracker.repo")) or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_binop_nested_fallback_is_flagged(self):
        tree = ast.parse('repo = (resolved["tracker.repo"] + "!") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_or_with_single_quoted_nested_subscript_is_flagged(self):
        tree = ast.parse("repo = label(resolved['tracker.repo']) or name\n")
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_get_with_default_argument_is_flagged(self):
        tree = ast.parse('repo = resolved.get("tracker.repo", name)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_keyword_key_and_default_is_flagged(self):
        tree = ast.parse('repo = resolved.get(key="tracker.repo", default=name)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_keyword_key_and_no_default_passes(self):
        tree = ast.parse('repo = resolved.get(key="tracker.repo")\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_positional_non_key_default_passes(self):
        tree = ast.parse('repo = resolved.get("other", name)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_keyword_non_key_default_passes(self):
        tree = ast.parse('repo = resolved.get(key="other", default=name)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_positional_none_default_passes(self):
        tree = ast.parse('repo = resolved.get("tracker.repo", None)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_get_with_positional_key_and_keyword_default_is_flagged(self):
        tree = ast.parse('repo = resolved.get("tracker.repo", default=name)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_positional_key_and_keyword_none_default_passes(self):
        tree = ast.parse('repo = resolved.get("tracker.repo", default=None)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_get_with_keyword_key_and_none_default_passes(self):
        tree = ast.parse('repo = resolved.get(key="tracker.repo", default=None)\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_get_with_positional_literal_default_is_flagged(self):
        tree = ast.parse('repo = resolved.get("tracker.repo", "tracker.repo")\n')
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])

    def test_get_with_keyword_key_and_literal_default_is_flagged(self):
        tree = ast.parse('repo = resolved.get(key="tracker.repo", default="tracker.repo")\n')
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])

    def test_ternary_with_subscript_fallback_is_flagged(self):
        tree = ast.parse('repo = resolved["tracker.repo"] if cond else fallback\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_ternary_with_get_fallback_is_flagged(self):
        tree = ast.parse('repo = resolved.get("tracker.repo") if cond else fallback\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_ternary_with_nested_keyword_get_is_flagged(self):
        tree = ast.parse('repo = label(resolved.get(key="tracker.repo")) if cond else fallback\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])

    def test_ternary_with_read_in_else_branch_is_flagged(self):
        tree = ast.parse('repo = fallback if cond else resolved["tracker.repo"]\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])

    def test_ternary_with_read_in_condition_is_flagged(self):
        tree = ast.parse('repo = x if resolved.get("tracker.repo") else fallback\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_ternary_with_unrelated_call_in_condition_passes(self):
        tree = ast.parse('repo = x if label(mode="tracker.repo") else fallback\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_ternary_without_a_read_passes(self):
        tree = ast.parse("repo = one if cond else other\n")
        self.assertEqual(_ternary_offenders(tree, "snippet"), [])

    def test_ternary_with_unrelated_keyword_literal_passes(self):
        tree = ast.parse('repo = label(mode="tracker.repo") if cond else other\n')
        self.assertEqual(_ternary_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_scan_flags_ternary_fallback(self):
        tmp = support.tmp_dir(self, "korapy-tracker-ternary-")
        with open(os.path.join(tmp.name, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved["tracker.repo"] if cond else name\n')
        self.assertEqual(_scan_offenders(tmp.name), ["mod.py:1"])

    def test_scan_reports_ternary_overlapping_get_default_once(self):
        tmp = support.tmp_dir(self, "korapy-tracker-ternary-dedupe-")
        with open(os.path.join(tmp.name, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved.get("tracker.repo", fb) if c else other\n')
        self.assertEqual(_scan_offenders(tmp.name), ["mod.py:1"])

    def test_scan_reports_or_overlapping_get_default_once(self):
        tmp = support.tmp_dir(self, "korapy-tracker-or-dedupe-")
        with open(os.path.join(tmp.name, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved.get("tracker.repo", fb) or other\n')
        self.assertEqual(_scan_offenders(tmp.name), ["mod.py:1"])

    def test_scan_keeps_distinct_offenders(self):
        tmp = support.tmp_dir(self, "korapy-tracker-dedupe-keep-")
        with open(os.path.join(tmp.name, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write('repo = resolved.get("tracker.repo", fb) or other\n')
            handle.write('repo = resolved["tracker.repo"] if c else other\n')
        self.assertEqual(_scan_offenders(tmp.name), ["mod.py:1", "mod.py:2"])

    def test_scan_reports_two_fallbacks_on_one_line_once(self):
        tmp = support.tmp_dir(self, "korapy-tracker-dedupe-line-")
        with open(os.path.join(tmp.name, "mod.py"), "w", encoding="utf-8") as handle:
            handle.write(
                'a = resolved.get("tracker.repo", x); b = resolved.get("tracker.repo", y)\n'
            )
        self.assertEqual(_scan_offenders(tmp.name), ["mod.py:1"])

    def test_or_with_unrelated_keyword_literal_passes(self):
        tree = ast.parse('repo = label(mode="tracker.repo") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_or_with_literal_only_in_default_slot_passes(self):
        tree = ast.parse('repo = resolved.get("other", "tracker.repo") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_or_with_keyword_default_literal_passes(self):
        tree = ast.parse('repo = resolved.get(key="other", default="tracker.repo") or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_or_with_default_only_keyword_literal_passes(self):
        tree = ast.parse('repo = label(resolved.get(default="tracker.repo")) or name\n')
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])

    def test_or_with_keyword_key_and_default_is_flagged(self):
        tree = ast.parse('repo = resolved.get(key="tracker.repo", default=name) or other\n')
        self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])
        self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])

    def test_get_with_keyword_non_key_literal_default_passes(self):
        tree = ast.parse('repo = resolved.get(key="other", default="tracker.repo")\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_get_with_default_only_keyword_literal_passes(self):
        tree = ast.parse('repo = resolved.get(default="tracker.repo")\n')
        self.assertEqual(_default_offenders(tree, "snippet"), [])
        self.assertEqual(_or_offenders(tree, "snippet"), [])

    def test_or_with_mutating_read_is_flagged(self):
        for method in ("pop", "setdefault"):
            for call in (
                f'resolved.{method}("tracker.repo")',
                f'resolved.{method}(key="tracker.repo")',
                f'label(resolved.{method}("tracker.repo"))',
            ):
                with self.subTest(call=call):
                    tree = ast.parse(f"repo = {call} or other\n")
                    self.assertEqual(_or_offenders(tree, "snippet"), ["snippet:1"])

    def test_mutating_read_with_default_is_flagged(self):
        for method in ("pop", "setdefault"):
            for args in ('"tracker.repo", name', 'key="tracker.repo", default=name'):
                with self.subTest(method=method, args=args):
                    tree = ast.parse(f"repo = resolved.{method}({args})\n")
                    self.assertEqual(_default_offenders(tree, "snippet"), ["snippet:1"])

    def test_ternary_with_mutating_read_is_flagged(self):
        for method in ("pop", "setdefault"):
            call = f'resolved.{method}("tracker.repo")'
            for line in (
                f"repo = x if {call} else fallback\n",
                f"repo = {call} if cond else fallback\n",
                f"repo = fallback if cond else {call}\n",
            ):
                with self.subTest(line=line):
                    tree = ast.parse(line)
                    self.assertEqual(_ternary_offenders(tree, "snippet"), ["snippet:1"])

    def test_mutating_read_without_a_tracker_repo_fallback_passes(self):
        for method in ("pop", "setdefault"):
            for line in (
                f'repo = resolved.{method}("tracker.repo")\n',
                f'repo = resolved.{method}("tracker.repo", None)\n',
                f'repo = resolved.{method}("other", name) or fallback\n',
                f'repo = resolved.{method}("other", "tracker.repo") or fallback\n',
            ):
                with self.subTest(line=line):
                    tree = ast.parse(line)
                    self.assertEqual(_or_offenders(tree, "snippet"), [])
                    self.assertEqual(_default_offenders(tree, "snippet"), [])
                    self.assertEqual(_ternary_offenders(tree, "snippet"), [])

    def test_plain_reads_without_a_fallback_pass(self):
        tree = ast.parse(
            'explicit = resolved["tracker.repo"]\nmaybe = resolved.get("tracker.repo")\n'
        )
        self.assertEqual(_or_offenders(tree, "snippet"), [])
        self.assertEqual(_default_offenders(tree, "snippet"), [])


if __name__ == "__main__":
    unittest.main()
