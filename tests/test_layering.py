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

#: Modules that may touch the outside world: the injectable seams plus
#: grandfathered direct uses a later ticket cuts. The ruff ``banned-api``
#: table in ``pyproject.toml`` forbids ``subprocess``, ``socket``,
#: ``urllib.request``, ``http.client`` and ``shutil.rmtree`` everywhere
#: else; its ``per-file-ignores`` must list exactly these files, and a
#: test in ``tests/test_lintconfig.py`` pins the two together. Each entry
#: names its reason, like the ``ALLOWED`` edges above.
SEAMS = frozenset(
    {
        # Operator script: git log through subprocess.
        "scripts/changelog.py",
        # Operator script: git through subprocess.
        "scripts/gen_releases_table.py",
        # Operator takeoff script: gates through subprocess.
        "scripts/pre_pr_check.py",
        # Operator release script: git and tags through subprocess.
        "scripts/release.py",
        # Failure notes name the TimeoutExpired type; the module spawns nothing.
        "src/korapy/accounts.py",
        # Probe seams: the loopback health reader (tests pass fetch) and the
        # systemd unit query (tests pass run).
        "src/korapy/dashboardapi.py",
        # The probe seam: one argv runner, tests inject.
        "src/korapy/deps.py",
        # The docker seam, plus proof-checked rmtree under --apply.
        "src/korapy/diskcli.py",
        # Probe seam: subprocess and urlopen readers, tests inject values.
        "src/korapy/doctor.py",
        # Hostname only, no traffic.
        "src/korapy/drive.py",
        # The one git seam: tests inject fakes.
        "src/korapy/gc.py",
        # Proof-checked rmtree fallback under --apply.
        "src/korapy/gccli.py",
        # The raw gh runner seam: tests build the same args.
        "src/korapy/github/gh.py",
        # The paced gh shim: Popen behind the depth guard.
        "src/korapy/github/gh_shim.py",
        # The http.client keep-alive seam, one subprocess per read saved.
        "src/korapy/github/transport.py",
        # The one local git runner behind the read-only git seams.
        "src/korapy/gitrun.py",
        # Grandfathered CLI runner use.
        "src/korapy/heavycli.py",
        # One subprocess seam per operation, tests inject.
        "src/korapy/heavy.py",
        # One seam for every hub network call.
        "src/korapy/hub.py",
        # run_in_lane takes run; tests inject fakes.
        "src/korapy/lane.py",
        # Hostname only, no traffic.
        "src/korapy/launch.py",
        # Hostname only, no traffic.
        "src/korapy/leakcli.py",
        # Production git runner; only main uses it, tests pass a fake.
        "src/korapy/mergesetup.py",
        # The one git seam here.
        "src/korapy/mergeup.py",
        # Socket address constants only; a pure helper, no traffic.
        "src/korapy/netbind.py",
        # Every git call goes through run.
        "src/korapy/push.py",
        # run defaults to subprocess; tests inject.
        "src/korapy/pushenv.py",
        # Failure notes name the TimeoutExpired type; the module spawns nothing.
        "src/korapy/quota_ledger.py",
        # Hostname only, no traffic.
        "src/korapy/registry.py",
        # Grandfathered resource probes.
        "src/korapy/resourcedoctor.py",
        # The dashboard server seam over stdlib http.server.
        "src/korapy/serve.py",
        # Hostname and disk usage only, no traffic.
        "src/korapy/snapshot.py",
        # Injected run_cmd and ls-remote seams, no defaults.
        "src/korapy/takeoff.py",
        # The cargo and docker seam: run takes every command, tests inject.
        "src/korapy/tuibuild.py",
        # The subprocess seam: list_units and start take run.
        "src/korapy/units.py",
        # run injects the git call for tests.
        "src/korapy/version.py",
        # The one git seam here.
        "src/korapy/worktrees.py",
    }
)

#: Modules that spell a ``["git", ...]`` argv. ``gitrun`` is the one
#: runner; every other entry is a runner or an injected-runner call a
#: later ticket routes or proves. A new git call goes through ``gitrun``
#: or an existing seam, never through a new entry here.
GIT_ARGV = frozenset(
    {
        # The one local git runner.
        "gitrun.py",
        # The report's own runner, kept separate on purpose (ADR 0003).
        "doctor.py",
        # Every call goes through the caller's injected runner.
        "drive.py",
        "push.py",
        # Not routed yet: each has its own timeout or failure contract.
        "gc.py",
        "mergesetup.py",
        "mergeup.py",
        "takeoff.py",
        "version.py",
        "worktrees.py",
    }
)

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
    # The held-ticket attention rows read the priority class through
    # the one resolver in the shared tracker vocabulary (and the rank
    # bar from it); both stay function-deferred, so hold still loads
    # without the GitHub adapters.
    "hold": {"settings", "tracker"},
    # The freshness default lives in accounts, the gate knobs in
    # settings; the provider and role states are pure.
    "quota": {"accounts", "settings"},
    # The loader seam runs through accounts; the policy view reads
    # board items through the one priority-class resolver in the
    # shared tracker vocabulary, so bare-low labels resolve there.
    # The dispatch kinds are the one tuple in admission, a pure core.
    "eligibility": {"accounts", "admission", "board", "tracker"},
    # Request types come from eligibility; ranks and labels follow the
    # shared tracker vocabulary.
    "policies": {"eligibility", "tracker"},
    # Priority ranks follow the shared tracker vocabulary; the
    # candidate shape is only named under TYPE_CHECKING. The dispatch
    # kinds are the one tuple in admission, a pure core.
    "ordering": {"admission", "tracker"},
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


def banned_api_hits(source, banned):
    """``(lineno, name)`` banned outside-world uses in ``source``.

    ``banned`` maps dotted names to messages, the ruff ``banned-api``
    table from ``pyproject.toml``. A module entry flags its import and
    any from-import beneath it, a star import included (which reports
    the module itself); a member entry (``shutil.rmtree``) flags its
    from-import and its attribute use, while a plain import of the
    parent stays clean. Mirrors TID251 at file level: a file needs a
    seam exemption exactly when this reports hits.
    """
    tree = ast.parse(source)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _banned_import(alias.name, banned):
                    found.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            for alias in node.names:
                if alias.name == "*":
                    if node.module and _banned_import(node.module, banned):
                        found.append((node.lineno, node.module))
                    continue
                full = f"{node.module}.{alias.name}" if node.module else alias.name
                if _banned_import(full, banned):
                    found.append((node.lineno, full))
        elif isinstance(node, ast.Attribute):
            dotted = _dotted(node)
            if dotted is not None and dotted in banned:
                found.append((node.lineno, dotted))
    return sorted(found)


def git_argv_lines(source):
    """Lines in ``source`` with a list or tuple literal starting ``"git"``."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.List, ast.Tuple))
        and node.elts
        and isinstance(node.elts[0], ast.Constant)
        and node.elts[0].value == "git"
    )


def _banned_import(name, banned):
    """Whether importing dotted ``name`` trips a ``banned`` entry."""
    return any(name == entry or name.startswith(entry + ".") for entry in banned)


def _dotted(node):
    """The dotted path of an attribute chain, None when not one."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def read_banned_api():
    """The ruff ``banned-api`` table: the single source the seam test reads."""
    import tomllib

    repo = pathlib.Path(__file__).resolve().parents[1]
    with open(repo / "pyproject.toml", "rb") as handle:
        config = tomllib.load(handle)
    return config["tool"]["ruff"]["lint"]["flake8-tidy-imports"]["banned-api"]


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


class SeamTest(unittest.TestCase):
    def test_no_pinned_module_is_a_seam(self):
        pinned = {f"src/korapy/{module}.py" for module in ALLOWED}
        self.assertEqual(
            pinned & set(SEAMS),
            set(),
            "pure cores touch no outside world (cut the seam use or unpin the module):\n"
            + "\n".join(sorted(pinned & set(SEAMS))),
        )

    def test_pinned_modules_import_no_banned_api(self):
        banned = read_banned_api()
        problems = []
        for module in sorted(ALLOWED):
            path = ROOT / f"{module}.py"
            bad = banned_api_hits(path.read_text(encoding="utf-8"), banned)
            problems.extend(f"{module}.py:{lineno}: {name}" for lineno, name in bad)
        self.assertEqual(
            problems,
            [],
            "pure cores import no banned API (route through a seam or cut the edge):\n"
            + "\n".join(problems),
        )


class GitRunnerTest(unittest.TestCase):
    def test_only_declared_modules_build_a_git_argv(self):
        found = {
            str(path.relative_to(ROOT)): lines
            for path in sorted(ROOT.rglob("*.py"))
            if (lines := git_argv_lines(path.read_text(encoding="utf-8")))
        }
        extra = {name: lines for name, lines in found.items() if name not in GIT_ARGV}
        self.assertEqual(extra, {}, "a local git runner: call korapy.gitrun or an existing seam")
        self.assertEqual(GIT_ARGV - set(found), set(), "stale GIT_ARGV entries: drop them")

    def test_the_collector_sees_each_argv_shape(self):
        self.assertEqual(git_argv_lines('run(["git", *args], cwd=cwd)\n'), [1])
        self.assertEqual(git_argv_lines('x = 1\nrun(("git", "status"))\n'), [2])
        self.assertEqual(git_argv_lines('run(["git"] + args)\n'), [1])
        self.assertEqual(git_argv_lines('run(("git",) + args)\n'), [1])
        self.assertEqual(git_argv_lines('run([])\nrun(["gh", "git"])\nname = "git"\n'), [])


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


BANNED = {
    "subprocess": "route through the seam",
    "socket": "route through the seam",
    "urllib.request": "route through the seam",
    "http.client": "route through the seam",
    "shutil.rmtree": "prove nothing is lost first",
}


class BannedApiCollectorTest(unittest.TestCase):
    def check(self, source):
        return banned_api_hits(source, BANNED)

    def test_a_banned_module_import_is_flagged(self):
        self.assertEqual(self.check("import subprocess\n"), [(1, "subprocess")])
        self.assertEqual(self.check("import socket\n"), [(1, "socket")])

    def test_a_banned_submodule_import_is_flagged(self):
        self.assertEqual(self.check("import urllib.request\n"), [(1, "urllib.request")])
        self.assertEqual(self.check("import http.client\n"), [(1, "http.client")])

    def test_a_sibling_submodule_import_is_clean(self):
        self.assertEqual(self.check("import urllib.parse\n"), [])
        self.assertEqual(self.check("import http.server\n"), [])

    def test_a_banned_from_import_is_flagged(self):
        self.assertEqual(self.check("from subprocess import run\n"), [(1, "subprocess.run")])
        self.assertEqual(self.check("from shutil import rmtree\n"), [(1, "shutil.rmtree")])

    def test_a_banned_star_import_is_flagged(self):
        self.assertEqual(self.check("from subprocess import *\n"), [(1, "subprocess")])
        self.assertEqual(self.check("from urllib.request import *\n"), [(1, "urllib.request")])
        self.assertEqual(self.check("from http.client import *\n"), [(1, "http.client")])

    def test_an_unbanned_star_import_is_clean(self):
        self.assertEqual(self.check("from os import *\n"), [])
        self.assertEqual(self.check("from shutil import *\n"), [])
        self.assertEqual(self.check("from urllib.parse import *\n"), [])

    def test_a_plain_parent_import_is_clean(self):
        self.assertEqual(self.check("import shutil\n"), [])
        self.assertEqual(self.check("import urllib\n"), [])

    def test_a_banned_member_use_is_flagged(self):
        self.assertEqual(self.check("import shutil\nshutil.rmtree(path)\n"), [(2, "shutil.rmtree")])

    def test_an_unbanned_member_use_is_clean(self):
        self.assertEqual(self.check("import shutil\nshutil.disk_usage(path)\n"), [])

    def test_unrelated_imports_are_clean(self):
        self.assertEqual(self.check("import os\nfrom korapy import settings\n"), [])


if __name__ == "__main__":
    unittest.main()
