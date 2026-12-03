"""Pre-push test selection: run the tests the push touches.

The hook used to run the whole suite on every push; the full suite is
the CI and takeoff gate now, so the hook runs the type check plus only
the test modules the push can affect:

- a push with no Python change and no test-consumed asset runs neither
  tests nor the type check;
- a change to a shared module or test-consumed asset falls back to the
  whole suite;
- otherwise each changed test module runs, plus every test module that
  imports a changed source module, resolved through one import graph.

Pure core, thin shell: `plan` decides over the changed paths and the
file bytes; the hook supplies both from git. Tests inject both;
nothing here touches git, the network, or the tree.
"""

import ast
from typing import NamedTuple

#: Changed files that prove nothing scoped: the suite root and its guard,
#: the settings registry every module reads, the package roots, the hooks
#: that gate the push itself, and the build files that shape every run.
#: A change to any of these runs the whole suite.
SHARED = frozenset(
    {
        "tests/__init__.py",
        "tests/suiteguard.py",
        "src/korapy/settings.py",
        "src/korapy/__init__.py",
        "src/korapy/hooks/commit-msg",
        "src/korapy/hooks/pre-push",
        ".githooks/commit-msg",
        ".githooks/pre-commit",
        ".githooks/pre-push",
        "pyproject.toml",
        "uv.lock",
        "Makefile",
        ".python-version",
        "src/korapy/system_deps.toml",
        "system-deps.toml",
    }
)

#: The hook's own sources live in two layouts: installed under
#: `core.hooksPath`, and packaged under `src/korapy/hooks/`. Either one
#: changed means the gate itself changed: run everything.
HOOK_PREFIXES = (".githooks/", "src/korapy/hooks/")

#: Non-Python files the suite reads: golden fixtures compared by value,
#: packaged templates, prompts, web assets, and the overlay template.
#: A change to any of these can break tests without touching Python,
#: so it runs the whole suite.
TEST_ASSET_PREFIXES = (
    "tests/golden/",
    "src/korapy/templates/",
    "src/korapy/prompts/",
    "src/korapy/web/",
)
TEST_ASSETS = frozenset({"src/korapy/overlay_template.md"})

#: A test module unittest discovery loads: `tests/test*.py`.
TEST_PREFIX = "tests/test"
PYTHON_SUFFIX = ".py"

#: Decision words the hook branches on.
PLAN_NONE = "none"
PLAN_FULL = "full"
PLAN_SUBSET = "subset"


class Plan(NamedTuple):
    """What the push should run: `none`, `full`, or `subset` with modules."""

    kind: str
    modules: tuple
    reason: str


def is_test(path):
    """True when unittest discovery loads `path` as a test module."""
    name = (path or "").replace("\\", "/")
    return name.startswith(TEST_PREFIX) and name.endswith(PYTHON_SUFFIX)


def _is_test_module(name):
    """True when dotted `name` is a test module discovery loads.

    The graph keys are dotted names and `is_test` decides over paths;
    this adapter is its only other reader, so one helper still defines
    what a test module is.
    """
    return is_test((name or "").replace(".", "/") + PYTHON_SUFFIX)


def is_python(path):
    """True when `path` is a Python file the type check covers."""
    return (path or "").endswith(PYTHON_SUFFIX)


def is_hook(path):
    """True when `path` is one of the gate's own sources."""
    name = (path or "").replace("\\", "/")
    return name in SHARED or name.startswith(HOOK_PREFIXES)


def is_test_asset(path):
    """True when `path` is a non-Python file the suite reads."""
    name = (path or "").replace("\\", "/")
    return name in TEST_ASSETS or name.startswith(TEST_ASSET_PREFIXES)


def module_name(path):
    """The dotted module for a tracked Python file, else None.

    `src/korapy/a/b.py` is `korapy.a.b`, `src/korapy/a/__init__.py` is
    `korapy.a`, `tests/test_x.py` is `tests.test_x`. Anything outside the
    package and the suite (a script, a hook, a one-off) has no module.
    """
    name = (path or "").replace("\\", "/")
    if name.startswith("src/"):
        name = name[len("src/") :]
    elif not name.startswith("tests/"):
        return None
    if not name.endswith(PYTHON_SUFFIX):
        return None
    dotted = name[: -len(PYTHON_SUFFIX)].replace("/", ".")
    if dotted.endswith(".__init__"):
        dotted = dotted[: -len(".__init__")]
    return dotted


def imports_of(module, source):
    """The `korapy.*` and `tests.*` modules `source` imports, by AST.

    `module` is the importer's own dotted name, so relative imports
    resolve: `from . import x` in `tests.test_a` is `tests.x`. A
    `from P import a` records `P.a` for each name, plus `P` itself when
    `P` is below the top level, so a change to the parent still matches.
    The bare top-level names (`korapy`, `tests`) are never recorded:
    every test imports from them, so keeping them would match every
    test to every change; their own `__init__` files are shared modules
    that run the whole suite anyway. Unparseable source yields no
    imports; the caller then falls back to the whole suite instead of
    trusting a partial graph.
    """
    try:
        tree = ast.parse(source or "")
    except (SyntaxError, ValueError):
        return None
    package = module.rpartition(".")[0] if "." in module else module
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "korapy" or alias.name.startswith(("korapy.", "tests.")):
                    found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            base = ("." * node.level + (node.module or "")).strip(".")
            if node.level:
                base = package + ("." + base if base else "")
                for alias in node.names:
                    if alias.name != "*":
                        found.add(base + "." + alias.name if base else alias.name)
                if base:
                    found.add(base)
            else:
                module = node.module or ""
                if module == "korapy" or module.startswith(("korapy.", "tests.")):
                    for alias in node.names:
                        if alias.name != "*":
                            found.add(module + "." + alias.name)
                    found.add(module)
    return {
        name
        for name in found
        if isinstance(name, str)
        and (name.startswith(("korapy.", "tests.")) and name not in ("korapy", "tests"))
    }


def build_graph(modules, read):
    """`{module: {imported modules}}` for `modules`, or None on any miss.

    `read(path)` returns the file text or None; a missing file or an
    unparseable one poisons the graph, and the caller runs the whole
    suite (fail closed: a partial graph would silently skip tests).
    """
    graph = {}
    for path in modules:
        name = module_name(path)
        if name is None:
            return None
        try:
            source = read(path)
        except OSError:
            return None
        if source is None:
            return None
        imports = imports_of(name, source)
        if imports is None:
            return None
        graph[name] = imports
    return graph


def _matches(dependency, changed):
    return dependency == changed or dependency.startswith(changed + ".")


def dependents(graph, changed):
    """Test modules importing `changed`, one hop.

    An importer counts when one of its dependencies is `changed`, lives
    under it, or is a package above it. This is deliberately one hop,
    not a transitive closure: a change that propagates through another
    source module is the takeoff and CI gate's job (they always run the
    whole suite), while the push gate stays a fast smoke. `changed`
    itself counts when it is a test module.
    """
    found = {
        name
        for name, deps in graph.items()
        if _is_test_module(name)
        and any(_matches(dep, changed) or _matches(changed, dep) for dep in deps)
    }
    if changed in graph and _is_test_module(changed):
        found.add(changed)
    return found


def plan(changed, modules, read):
    """What this push should run: a Plan over the changed paths.

    `changed` are the pushed paths, `modules` every Python file the
    graph may need, `read(path)` the file bytes. Returns `full` for a
    shared, hook, test-asset, or unresolvable change; `none` when
    neither Python nor a test-consumed asset changed; else `subset`
    with the sorted test modules to run.
    """
    changed = [(p or "").replace("\\", "/") for p in changed or ()]
    if any(is_hook(p) for p in changed):
        return Plan(PLAN_FULL, (), "a hook, shared module or build file changed")
    if any(is_test_asset(p) for p in changed):
        return Plan(PLAN_FULL, (), "a test-consumed asset changed")
    python = [p for p in changed if is_python(p)]
    if not python:
        return Plan(PLAN_NONE, (), "no Python file or test-consumed asset changed")
    graph = build_graph(modules, read)
    if graph is None:
        return Plan(PLAN_FULL, (), "the import graph is incomplete")
    selected = set()
    for path in python:
        name = module_name(path)
        if name is None or name not in graph:
            return Plan(PLAN_FULL, (), f"{path or '?'} maps to no known module")
        selected.update(dependents(graph, name))
    return Plan(
        PLAN_SUBSET, tuple(sorted(selected)), f"{len(selected)} test module(s) import the change"
    )


def report(plan_):
    """The hook's one-line plan: `none <why>`, `full <why>`, or `subset m ...`."""
    if plan_.kind == PLAN_SUBSET:
        return " ".join([PLAN_SUBSET, *plan_.modules])
    return f"{plan_.kind} {plan_.reason}"
