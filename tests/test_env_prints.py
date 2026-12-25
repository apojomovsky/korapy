"""The environment guard: no test prints environment values when it fails.

`assertIn`, `assertEqual` and the other helpers put the whole operand in
their message, so `assertNotIn(name, os.environ)` writes every variable,
tokens included, to the log of a failed run. `os.environ.keys()` is no
fix: its repr holds the values too. Compare names instead, for example
`assertNotIn(name, sorted(os.environ))`, or `support.env_diff(got, want)`.

The scan reads each test file with `ast` and refuses an operand that
shows an environment in:

- any `assert*` helper, including a mock's `assert_called_with`; these
  also refuse a value that only has an environment's name (`env`,
  `environ`, `x.env`, `x["env"]`, an item of `x.envs`), since the scan
  cannot see where that came from;
- `fail`, `subTest`, `print`, an `AssertionError`, the message of an
  `assert` and any f-string; these refuse only what provably comes from
  the process environment, so a loop over literal fakes can still name
  its case.

It follows plain assignments inside a file, not calls: an environment
that a helper function returns under another name is out of its reach.
A justified case carries `# env-print-ok: <reason>` on the call's first
line.
"""

import ast
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tests import support

TESTS = pathlib.Path(__file__).resolve().parent

NAMES = {"env", "environ"}
#: Calls that take operands for a callable, and print none of them.
CALLERS = ("assertRaises", "assertWarns", "assertLogs", "assertNoLogs")
#: Calls that print a mapping's names only, but the items of a view.
NAME_LISTS = {"sorted", "set", "frozenset", "list", "tuple"}
#: Calls whose result shows whatever the argument shows.
COPIES = {"dict", "str", "repr", "copy", "deepcopy", "dumps", "pformat"}
OK_RE = re.compile(r"#\s*env-print-ok:\s*\S")
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


def _called(node):
    """The last name of what a call calls, else an empty string."""
    func = node.func
    return getattr(func, "attr", None) or getattr(func, "id", "")


class _Shows:
    """Whether an expression's repr holds environment values.

    `real` holds the names bound to the process environment. `by_name`
    also counts anything that is called an environment.
    """

    def __init__(self, real, by_name):
        self.real = real
        self.by_name = by_name

    def _proven(self):
        return _Shows(self.real, by_name=False)

    def mapping(self, node):
        """True when `node` is an environment mapping."""
        if isinstance(node, ast.Name):
            return node.id in self.real or (self.by_name and node.id in NAMES)
        if isinstance(node, ast.Attribute):
            if node.attr == "environ":
                return True
            return self.by_name and node.attr in NAMES
        if isinstance(node, ast.Subscript):
            return self.by_name and self._is_env_key(node.slice)
        if isinstance(node, ast.Dict):
            spread = [v for k, v in zip(node.keys, node.values, strict=True) if k is None]
            return any(map(self.mapping, spread))
        if isinstance(node, ast.DictComp):
            return self._comprehension(node, node.value)
        if isinstance(node, ast.BinOp):
            return self.mapping(node.left) or self.mapping(node.right)
        if isinstance(node, ast.BoolOp):
            return any(map(self.mapping, node.values))
        if isinstance(node, ast.IfExp):
            return self.mapping(node.body) or self.mapping(node.orelse)
        if isinstance(node, ast.Call):
            called = _called(node)
            if called == "clean_env":
                return not node.args or self._proven().mapping(node.args[0])
            if called == "get" and node.args:
                return self.by_name and self._is_env_key(node.args[0])
            if called == "copy" and isinstance(node.func, ast.Attribute) and not node.args:
                return self.mapping(node.func.value)
            if called in COPIES:
                spread = [k.value for k in node.keywords if k.arg is None]
                return any(map(self.mapping, [*node.args, *spread]))
        return False

    def view(self, node):
        """True for the `values()` or `items()` of an environment."""
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("values", "items")
            and self.mapping(node.func.value)
        )

    def shows(self, node):
        if self.mapping(node) or self.view(node):
            return True
        if isinstance(node, ast.Call):
            called = _called(node)
            if called == "keys" and isinstance(node.func, ast.Attribute):
                return self.mapping(node.func.value)
            if called in NAME_LISTS:
                return any(map(self._shows_items, node.args))
            return called in COPIES and any(map(self.shows, node.args))
        if isinstance(node, ast.JoinedStr):
            proven = self._proven()
            parts = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
            return any(map(proven.shows, parts))
        if isinstance(node, ast.BinOp):
            return self.shows(node.left) or self.shows(node.right)
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return any(map(self.shows, node.elts))
        if isinstance(node, ast.Dict):
            return any(map(self.shows, node.values))
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
            return self._comprehension(node, node.elt)
        return False

    def _shows_items(self, node):
        """What a list of `node` shows: a mapping lists its names only."""
        keys = isinstance(node, ast.Call) and _called(node) == "keys"
        return not keys and not self.mapping(node) and self.shows(node)

    def _comprehension(self, node, result):
        """True when `result` uses a value taken from an environment's view."""
        taken = set()
        for gen in node.generators:
            if self.view(gen.iter):
                target = gen.target
                if _called(gen.iter) == "items" and isinstance(target, ast.Tuple):
                    target = target.elts[-1]
                taken |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
        return any(isinstance(n, ast.Name) and n.id in taken for n in ast.walk(result))

    @staticmethod
    def _is_env_key(node):
        return isinstance(node, ast.Constant) and node.value in NAMES


def _own_nodes(scope):
    """The nodes of `scope`, without those of the functions inside it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, SCOPES):
            stack.extend(ast.iter_child_nodes(node))


def _bindings(nodes):
    """`(name, value)` for each plain assignment."""
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value:
            targets = [node.target]
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                yield target.id, node.value


def _printed(node):
    """`(operands, by_name)`: what `node` prints when a test fails."""
    if isinstance(node, ast.Assert):
        return [node.msg] if node.msg else [], False
    if not isinstance(node, ast.Call):
        return [], False
    called = _called(node)
    operands = [
        *(a.value if isinstance(a, ast.Starred) else a for a in node.args),
        *(k.value for k in node.keywords),
    ]
    if called.startswith("assert") and not called.startswith(CALLERS):
        return operands, True
    if called in ("fail", "subTest", "print", "AssertionError"):
        return operands, False
    return [], False


def leaks(source):
    """The sorted lines of `source` where a failing test prints an environment."""
    lines = source.splitlines()
    found = set()

    def visit(scope, real, listed):
        nodes = list(_own_nodes(scope))
        real, listed = set(real), set(listed)
        for node in nodes:
            # `for seen in git.envs`: each item is an environment by name.
            if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                if getattr(node.iter, "attr", getattr(node.iter, "id", "")) == "envs":
                    listed.add(node.target.id)
        size = -1
        while size != len(real):  # an alias of an alias needs another pass
            size = len(real)
            proof = _Shows(real, by_name=False)
            real |= {name for name, value in _bindings(nodes) if proof.shows(value)}
        for node in nodes:
            operands, by_name = _printed(node)
            check = _Shows(real | listed if by_name else real, by_name)
            if any(map(check.shows, operands)) and not OK_RE.search(lines[node.lineno - 1]):
                found.add(node.lineno)
            if isinstance(node, SCOPES):
                visit(node, real, listed)

    visit(ast.parse(source), set(), set())
    return sorted(found)


class NoTestPrintsTheEnvironment(unittest.TestCase):
    def test_no_test_prints_the_environment(self):
        # File and line only: the guard never quotes what it found.
        found = [
            f"{path.relative_to(TESTS.parent).as_posix()}:{line}"
            for path in sorted(TESTS.rglob("*.py"))
            for line in leaks(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(found, [], "compare names: sorted(env) or support.env_diff(got, want)")


class Scan(unittest.TestCase):
    def test_each_leaking_spelling_is_flagged(self):
        for source in (
            "self.assertIn('A', os.environ)",
            "self.assertNotIn('A', os.environ.keys())",
            "self.assertNotIn('A', environ)",
            "self.assertIn('A', os.environ.copy())",
            "self.assertIn('A', dict(os.environ))",
            "self.assertIn('A', clean_env())",
            "self.assertIn('A', gitenv.clean_env(os.environ))",
            "self.assertIn('A', env)",
            "self.assertIn('A', self.env)",
            "self.assertIn('A', seen['env'])",
            "self.assertIsNone(spawn.call_args[1].get('env'))",
            "self.assertIn('v', env.values())",
            "self.assertIn(('A', 'v'), sorted(os.environ.items()))",
            "self.assertEqual({}, env)",
            "self.assertEqual(first=env, second={})",
            "self.assertDictEqual({**os.environ, 'A': '1'}, {})",
            "self.assertEqual(os.environ | {'A': '1'}, {})",
            "self.assertEqual([v for k, v in os.environ.items()], [])",
            "self.assertIsNot(value, os.environ)",
            "env = dict(os.environ)\nself.assertTrue(ok, f'under {env}')",
            "self.assertTrue(ok, 'under %s' % os.environ)",
            "self.assertTrue(ok, str(dict(os.environ)))",
            "run.assert_called_once_with(['git'], env=os.environ)",
            "self.fail(f'{os.environ!r}')",
            "self.subTest(env=os.environ)",
            "print(os.environ)",
            "raise AssertionError(f'{dict(os.environ)}')",
            "assert ok, os.environ",
            "got = clean_env()\nself.assertIn('A', got)",
            "a = {k: v for k, v in os.environ.items() if k}\nb = a\nself.assertIn('A', b)",
            "text = str(os.environ)\nself.fail(text)",
            "for seen in git.envs:\n    self.assertIsNone(seen)",
            "kept = dict(os.environ)\ndef test(self):\n    self.assertIn('A', kept)",
            "self.assertIn('A', env)  # env-print-ok:",
        ):
            with self.subTest(source=source):
                self.assertEqual(len(leaks(source)), 1)

    def test_a_check_on_names_or_on_one_value_passes(self):
        for source in (
            "self.assertIn('A', sorted(os.environ))",
            "self.assertIn('A', sorted(os.environ.keys()))",
            "self.assertEqual(set(env), {'A'})",
            "self.assertEqual(len(env), 1)",
            "self.assertTrue('A' in env, 'A is missing')",
            "self.assertEqual(env['A'], '1')",
            "self.assertEqual(os.environ.get('A'), '1')",
            "self.assertEqual([k for k, v in os.environ.items() if v], [])",
            "self.assertEqual(support.env_diff(seen['env'], want), [])",
            "self.assertEqual(clean_env(env), {'PATH': '/bin'})",
            "for env in ({'A': '1'},):\n    self.assertTrue(ok, f'under {env}')",
            "self.assertEqual(paths.state_dir(env), '/x')",
            "with self.assertRaises(ValueError):\n    pass",
            "self.assertRaises(ValueError, parse, env)",
            "for env in ({'A': '1'},):\n    self.subTest(env=env)",
            "def one():\n    got = clean_env()\ndef two(self):\n    self.assertIn('A', got)",
            "self.assertIn('A', env)  # env-print-ok: a literal fake",
        ):
            with self.subTest(source=source):
                self.assertEqual(leaks(source), [])

    def test_the_flagged_line_is_the_call(self):
        source = "x = 1\nself.assertIn(\n    'A',\n    os.environ,\n)\n"
        self.assertEqual(leaks(source), [2])


class WhatAFailurePrints(unittest.TestCase):
    """The rule's ground truth: a real failing test under a fake variable."""

    def output(self, check):
        """What the failing `check` prints, in a process holding only fakes."""
        body = (
            "import os, unittest\n"
            "class T(unittest.TestCase):\n"
            "    maxDiff = None\n"
            f"    def test(self):\n        {check}\n"
            "unittest.main()\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", body],
                cwd=tmp,
                env={"FAKE_NAME": "fake-value"},
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        self.assertEqual(proc.returncode, 1)
        return proc.stdout + proc.stderr

    def test_the_mapping_and_its_keys_print_values_and_sorted_does_not(self):
        for operand, shown in (
            ("os.environ", True),
            ("os.environ.keys()", True),
            ("sorted(os.environ)", False),
        ):
            with self.subTest(operand=operand):
                check = f"self.assertNotIn('FAKE_NAME', {operand})"
                self.assertEqual("fake-value" in self.output(check), shown)
                self.assertEqual(bool(leaks(check)), shown)


class EnvDiff(unittest.TestCase):
    def test_it_names_what_differs_and_shows_no_value(self):
        with mock.patch.dict(os.environ, {"SAME": "1", "OTHER": "a", "GONE": "b"}, clear=True):
            diff = support.env_diff(os.environ, {"SAME": "1", "OTHER": "c", "NEW": "d"})
        self.assertEqual(diff, ["GONE", "NEW", "OTHER"])

    def test_equal_environments_differ_in_nothing(self):
        self.assertEqual(support.env_diff({"A": "1"}, {"A": "1"}), [])

    def test_no_environment_differs_from_every_name(self):
        self.assertEqual(support.env_diff(None, {"A": "1"}), ["A"])
