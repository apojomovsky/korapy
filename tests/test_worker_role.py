"""One spelling of the worker role: `prompts.WORKER_ROLE`. Source scan only.

The guard parses the package and the scripts and fails on any other
`"worker"` literal, so a reader that grows its own copy of the role
fails here. The word also names things that are not the role: the
timeline's `worker` step, its display word and the `worker` part of the
`why` document. Those are exempt by the exact shape they appear in,
never by file, so a role beside them is still caught. Reshaping one of
them fails here too: update its shape in `_not_the_role`.
"""

import ast
import pathlib
import unittest

from korapy import prompts, resources

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = "src/korapy/prompts.py"


#: The statements that use the word for something else, spelled exactly:
#: the display word of an unnamed worker, and the `why` document's part.
NOT_THE_ROLE = {
    "src/korapy/timeline.py": "display = _named(table, latest.get('agent'), 'worker')",
    "src/korapy/why.py": "worker = doc.get('worker')",
}


def _not_the_role(name, node, parents):
    """Whether the literal `node` names something other than the role."""
    parent = parents[node]
    above = parents.get(parent)
    if isinstance(above, ast.Assign) and ast.unparse(above) == NOT_THE_ROLE.get(name):
        return True
    if name == "src/korapy/timeline.py":
        if isinstance(parent, ast.Call) and ast.unparse(parent.func) == "_step":
            return node is parent.args[0]
        return isinstance(above, ast.Assign) and ast.unparse(above.targets[0]) == "STEPS"
    if name == "src/korapy/why.py" and isinstance(parent, ast.Dict):
        pairs = zip(parent.keys, parent.values)
        return any(key is node and ast.unparse(value) == "worker" for key, value in pairs)
    return False


def role_literals(name, source):
    """The line of every literal in `source` that spells the worker role."""
    tree = ast.parse(source, filename=name)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and node.value == prompts.WORKER_ROLE
        and not _not_the_role(name, node, parents)
    ]


class WorkerRoleSpellingTest(unittest.TestCase):
    def test_only_the_owner_spells_the_role(self):
        found = []
        for top in ("src", "scripts"):
            for path in sorted((ROOT / top).rglob("*.py")):
                name = path.relative_to(ROOT).as_posix()
                lines = role_literals(name, path.read_text(encoding="utf-8"))
                found.extend((name, line) for line in lines)
        self.assertEqual(
            [name for name, _line in found],
            [OWNER],
            f"spelled outside {OWNER}: {found}. For the agent role, read "
            "prompts.WORKER_ROLE. If the word is not the role (a timeline step, a "
            "display word, a document key), exempt that exact shape in _not_the_role.",
        )

    def test_the_scan_catches_a_role_beside_an_exempt_word(self):
        for name, source in (
            ("src/korapy/timeline.py", 'entry.get("role") == "worker"'),
            ("src/korapy/timeline.py", '_step("worker", "worker")'),
            ("src/korapy/timeline.py", 'x = _named(table, agent, "worker")'),
            ("src/korapy/why.py", 'entry.get("role") == "worker"'),
            ("src/korapy/why.py", 'x = {"worker": 1}'),
            ("src/korapy/why.py", 'x = doc.get("worker")'),
            ("src/korapy/drive.py", '_step("worker", "now")'),
            ("src/korapy/drive.py", 'def f(role="worker"): pass'),
        ):
            with self.subTest(name=name, source=source):
                self.assertEqual(role_literals(name, source), [1])

    def test_the_wire_spelling_and_the_default(self):
        # The spelling is recorded in session dirs and registry entries
        # and read by the web and terminal clients, so it is pinned.
        self.assertEqual(prompts.WORKER_ROLE, "worker")
        self.assertIn(prompts.WORKER_ROLE, prompts.ROLES)
        self.assertEqual(prompts.DEFAULT_ROLE, prompts.WORKER_ROLE)
        self.assertEqual(resources.Request().role, prompts.DEFAULT_ROLE)
        self.assertIn(prompts.WORKER_ROLE, resources.DEFAULT_ROLE_CHARGES)


if __name__ == "__main__":
    unittest.main()
