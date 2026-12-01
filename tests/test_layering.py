"""The layering test: the pure cores import only what is declared.

Admission, eligibility, policies, hold, the quota gate and the
ordering core decide over plain data; ``paths`` resolves directories.
None of them may load the GitHub adapters, the drive or any other
higher layer to be imported, or import order becomes load-bearing and
"GitHub stays behind the tracker and forge interfaces" cannot be
checked mechanically (AR-25). The static test parses each
module, top-level and function-level imports alike, and fails on any
``korapy`` import outside the declared set below. Additions need an
explicit allow-list entry with a comment. The transitive test then
imports each module in a fresh interpreter and fails when
``korapy.github`` rode along, so a declared edge can never smuggle
the adapter graph back in transitively.

``if TYPE_CHECKING:`` imports are not load edges and are skipped, so
annotations may name higher layers for the type checker.
"""

import ast
import os
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1] / "src" / "korapy"

#: Allowed ``korapy`` imports per pinned module: the top-level name
#: after ``korapy`` (``settings`` for ``from korapy import settings``).
#: ``paths`` is the bottom layer and imports nothing. The rest are
#: grandfathered edges a later ticket cuts; each names its reason.
ALLOWED = {
    # No korapy import at any level: every reader goes through paths.
    "paths": set(),
    # The host caps live in settings; the admit verdict itself is pure.
    "admission": {"settings"},
    # The board hold label lives in settings; the predicate is pure.
    # The held-ticket attention rows read the effective priority
    # through board and the rank bar from the shared tracker
    # vocabulary; both stay function-deferred, so hold still loads
    # without the GitHub adapters.
    "hold": {"settings", "board", "tracker"},
    # The freshness default lives in accounts, the gate knobs in
    # settings; the provider and role states are pure.
    "quota": {"accounts", "settings"},
    # The loader seam runs through accounts; the policy view reads
    # board items without calling the tracker.
    "eligibility": {"accounts", "board"},
    # Request types come from eligibility; ranks and labels follow the
    # shared tracker vocabulary.
    "policies": {"eligibility", "tracker"},
    # Priority ranks follow the shared tracker vocabulary; the
    # candidate shape is only named under TYPE_CHECKING.
    "ordering": {"tracker"},
}


def korapy_imports(tree):
    """Every ``(lineno, name)`` korapy import in ``tree``, by module.

    ``import korapy.x`` and ``from korapy[.x] import ...`` both report
    ``x``; ``from korapy import x`` reports ``x``. Imports under
    ``if TYPE_CHECKING:`` are skipped: they never run.
    """
    found = []

    def visit(node, type_checking=False):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and _is_type_checking(child.test):
                visit(child, type_checking=True)
                continue
            if isinstance(child, (ast.Import, ast.ImportFrom)):
                if type_checking:
                    continue
                found.extend(_names(child))
            else:
                visit(child, type_checking=type_checking)

    visit(tree)
    return found


def _is_type_checking(test):
    """Whether an ``if`` test is a ``TYPE_CHECKING`` guard."""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _names(node):
    """``(lineno, name)`` pairs for one import node, korapy ones only.

    Relative imports resolve to the importing package: every pinned
    module lives directly under ``korapy``, so ``from . import sibling``
    and ``from .sibling import ...`` both report ``sibling``.
    """
    if isinstance(node, ast.Import):
        return [
            (node.lineno, alias.name.split(".")[1])
            for alias in node.names
            if alias.name.startswith("korapy.")
        ]
    if node.level:
        if node.module:
            return [(node.lineno, node.module.split(".")[0])]
        return [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
    if node.module == "korapy":
        return [(node.lineno, alias.name.split(".")[0]) for alias in node.names]
    if (node.module or "").startswith("korapy."):
        return [(node.lineno, node.module.split(".")[1])]
    return []


def violations(module, source):
    """Declared-but-missing allowance gaps for one module's source."""
    tree = ast.parse(source)
    return [(lineno, name) for lineno, name in korapy_imports(tree) if name not in ALLOWED[module]]


class LayeringTest(unittest.TestCase):
    def test_pinned_modules_import_only_what_is_declared(self):
        problems = []
        for module in sorted(ALLOWED):
            path = ROOT / f"{module}.py"
            bad = violations(module, path.read_text(encoding="utf-8"))
            problems.extend(f"{module}.py:{lineno}: korapy.{name}" for lineno, name in bad)
        self.assertEqual(
            problems,
            [],
            "forbidden korapy imports (declare them in ALLOWED or cut the edge):\n"
            + "\n".join(problems),
        )


class TransitiveTest(unittest.TestCase):
    def test_pinned_modules_load_without_the_github_adapters(self):
        failures = []
        for module in sorted(ALLOWED):
            code = (
                f"import korapy.{module}\n"
                "import sys\n"
                "bad = sorted(\n"
                "    m for m in sys.modules\n"
                "    if m == 'korapy.github' or m.startswith('korapy.github.')\n"
                ")\n"
                "print(','.join(bad))\n"
            )
            env = dict(os.environ, PYTHONPATH=_src_path())
            proc = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                env=env,
            )
            if proc.returncode != 0:
                failures.append(f"{module}.py: cannot be imported: {proc.stderr.strip()}")
            elif proc.stdout.strip():
                failures.append(f"{module}.py loads korapy.github: {proc.stdout.strip()}")
        self.assertEqual(
            failures,
            [],
            "pinned modules must load without the GitHub adapters:\n" + "\n".join(failures),
        )


def _src_path():
    """The ``src`` dir on ``PYTHONPATH``, ahead of anything installed."""
    src = str(ROOT.parent)
    existing = os.environ.get("PYTHONPATH", "")
    return src + (os.pathsep + existing if existing else "")


class CollectorTest(unittest.TestCase):
    def check(self, module, source):
        return violations(module, source)

    def test_a_forbidden_top_level_import_is_flagged(self):
        self.assertEqual(self.check("admission", "from korapy import drive\n"), [(1, "drive")])

    def test_a_forbidden_function_level_import_is_flagged(self):
        source = "def leaf(path):\n    from korapy import prompts\n    return path\n"
        self.assertEqual(self.check("paths", source), [(2, "prompts")])

    def test_a_declared_import_is_clean(self):
        self.assertEqual(self.check("admission", "from korapy import settings\n"), [])
        self.assertEqual(self.check("ordering", "from korapy import tracker as iface\n"), [])

    def test_stdlib_imports_are_ignored(self):
        source = "import os\nfrom korapy import settings\n"
        self.assertEqual(self.check("admission", source), [])

    def test_relative_imports_report_their_target(self):
        self.assertEqual(self.check("admission", "from . import sibling\n"), [(1, "sibling")])
        self.assertEqual(self.check("admission", "from .sibling import helper\n"), [(1, "sibling")])

    def test_type_checking_imports_are_not_load_edges(self):
        source = (
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from korapy.eligibility import StartRequest\n"
        )
        self.assertEqual(self.check("ordering", source), [])

    def test_dotted_type_checking_imports_are_not_load_edges(self):
        source = (
            "import typing\n"
            "if typing.TYPE_CHECKING:\n"
            "    from korapy.eligibility import StartRequest\n"
        )
        self.assertEqual(self.check("ordering", source), [])

    def test_submodule_import_reports_its_top_level_name(self):
        self.assertEqual(
            self.check("paths", "from korapy.prompts import ROLES\n"), [(1, "prompts")]
        )
        self.assertEqual(self.check("paths", "import korapy.prompts\n"), [(1, "prompts")])

    def test_a_bare_package_import_is_no_edge(self):
        self.assertEqual(self.check("paths", "import korapy\n"), [])


if __name__ == "__main__":
    unittest.main()
