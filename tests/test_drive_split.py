"""Stages 1 and 2 of the drive split: state helpers live in `drivestate`, maps in `repomaps`.

The seven read-path and operator modules take lock, journal, day,
pause, timer and repo-map helpers from the new modules, never through
`korapy.drive`; no module reaches a private `drive._` name; and the
names `drive` keeps are the same objects, so there is still one
resolver per fact. Reading source text and comparing objects touches
nothing outside the tree: no subprocess, no network, no state dir.
"""

import ast
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "korapy"

#: Modules that must take their helpers from `drivestate`/`repomaps`.
OFF_DRIVE = (
    "snapshot",
    "doctor",
    "freezecli",
    "syncli",
    "boardcli",
    "repocli",
    "mirrorcli",
)

#: Every name stage 1 moved into `drivestate`.
DRIVESTATE_NAMES = (
    "LOCK_NAME",
    "LockHeld",
    "LockError",
    "lock_path",
    "check_lock",
    "drive_lock",
    "DRIVE_DIRNAME",
    "JOURNAL_NAME",
    "JOURNAL_ARCHIVE_PREFIX",
    "JOURNAL_MAX",
    "ARCHIVE_KEEP_DAYS",
    "PAUSE_NAME",
    "DAY_NAME",
    "JournalError",
    "drive_dir",
    "journal_path",
    "pause_path",
    "day_path",
    "log_event",
    "pause_reason",
    "read_day_count",
    "write_day_count",
    "drive_status",
    "TIMER_NAME",
    "SERVICE_NAME",
    "TIMER_TIMEOUT_S",
    "SERVICE_TIMEOUT_START_SEC",
    "timer_state",
    "timer_dir",
    "unit_paths",
    "fail_unit_path",
    "failure_hook_problem",
)

#: Every per-project map and liveness-input name living in `repomaps`,
#: re-exported by `drive` as the same object.
REPOMAPS_NAMES = (
    "production_repo_maps",
    "resolved_entries",
    "is_project_maps",
    "tracker_key",
    "project_tracker_key",
    "area_configs_for",
    "entry_for_claim",
    "status_live_keys",
    "production_orphan_inputs",
    "production_stuck_inputs",
    "degraded_live_units",
    "production_status_live_keys",
)


def _module_imports(tree, module):
    """`(line, bound names)` of every import of `korapy.<module>` in `tree`.

    The one walk every guard here shares, so they agree on what imports
    the module: `import korapy.module`, `from korapy import module` and
    `from korapy.module import name`, plus the relative twins of the
    last two (`from . import module`, `from .module import name`).
    A relative import reads as rooted at `korapy` at any depth.
    """
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            aliases = [alias for alias in node.names if alias.name == f"korapy.{module}"]
        elif isinstance(node, ast.ImportFrom):
            source = node.module or ""
            if node.level:
                source = f"korapy.{source}" if source else "korapy"
            if source == f"korapy.{module}":
                imports.append((node.lineno, {module}))
                continue
            aliases = [a for a in node.names if source == "korapy" and a.name == module]
        else:
            continue
        if aliases:
            imports.append((node.lineno, {alias.asname or module for alias in aliases}))
    return imports


def drive_imports(path):
    """Line numbers where file `path` imports `korapy.drive` itself."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [line for line, _ in _module_imports(tree, "drive")]


def _private_uses(path, module):
    """Line numbers where file `path` reaches a private `korapy.<module>` name.

    Covers the attribute form (`module._attr`, through any import alias
    or the dotted `korapy.module._attr`), `from ...module import _name`
    from-imports, and `getattr` on the module. A `getattr` passes only
    with a literal public name: a computed, starred or keyword name
    could be private and the walk cannot tell, so it is flagged.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for _, bound in _module_imports(tree, module):
        names |= bound

    def is_module(node):
        if isinstance(node, ast.Name):
            return node.id in names
        return (
            isinstance(node, ast.Attribute)
            and node.attr == module
            and isinstance(node.value, ast.Name)
            and node.value.id == "korapy"
        )

    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if is_module(node.value) and node.attr.startswith("_"):
                hits.append(node.lineno)
        elif isinstance(node, ast.ImportFrom):
            if (
                node.module is not None
                and node.module.split(".")[-1] == module
                and any(alias.name.startswith("_") for alias in node.names)
            ):
                hits.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and node.args
            and is_module(node.args[0])
            and not (len(node.args) >= 2 and _is_public_literal(node.args[1]))
        ):
            hits.append(node.lineno)
    return hits


def _is_public_literal(node):
    """Whether `node` is a string constant naming a public attribute."""
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and not node.value.startswith("_")
    )


def private_syncli_uses(path):
    """Line numbers where file `path` reaches a private `syncli._` name."""
    return _private_uses(path, "syncli")


def private_drive_uses(path):
    """Line numbers where file `path` reaches a private `drive._` name."""
    return _private_uses(path, "drive")


class DriveSplitTest(unittest.TestCase):
    def test_read_paths_no_longer_import_drive(self):
        for name in OFF_DRIVE:
            with self.subTest(module=name):
                self.assertEqual(drive_imports(SRC / f"{name}.py"), [])

    def test_no_module_imports_a_private_drive_name(self):
        for path in sorted(SRC.rglob("*.py")):
            if path.name == "drive.py":
                continue
            with self.subTest(module=str(path.relative_to(SRC))):
                self.assertEqual(private_drive_uses(path), [])

    def uses(self, finder, source):
        with tempfile.TemporaryDirectory(prefix="korapy-private-uses-") as tmp:
            path = Path(tmp) / "mod.py"
            path.write_text(source, encoding="utf-8")
            return finder(path)

    #: Each private-use shape, spelled for a module `{m}`.
    PRIVATE_SHAPES = (
        "from korapy import {m} as s\ns._git()\n",
        "import korapy.{m} as s\ns._git()\n",
        "from . import {m}\n{m}._git()\n",
        "from .{m} import git\n{m}._git()\n",
        "from .{m} import _git\n",
        "import korapy.{m}\n{m}._git()\n",
        "import korapy.{m}\nkorapy.{m}._git()\n",
        "from korapy import {m}\n{m}._git()\n",
        "from korapy.{m} import git\n{m}._git()\n",
        "from korapy.{m} import _git\n",
        "import korapy.{m} as a\nimport korapy.{m} as b\na.git()\nb._git()\n",
        "from korapy import {m} as s\ngetattr(s, '_git')\n",
        "from korapy import {m}\ngetattr({m}, name)\n",
        "from korapy import {m}\ngetattr({m}, name, None)\n",
        "from korapy import {m} as s\ngetattr(s, '_' + name)\n",
        "from korapy import {m}\ngetattr({m}, f'_{{name}}')\n",
        "from korapy import {m}\ngetattr({m}, *args)\n",
        "from korapy import {m}\ngetattr({m}, name='_git')\n",
        "import korapy.{m}\ngetattr(korapy.{m}, name)\n",
    )

    #: Shapes that must stay clean, so the guard is not a blanket ban.
    PUBLIC_SHAPES = (
        "from korapy import {m}\n{m}.git()\n",
        "from korapy.{m} import git\ngit()\n",
        "from korapy import {m}\ngetattr({m}, 'git')\n",
        "from korapy import {m}\ngetattr({m}, 'git', None)\n",
        "from korapy import {m}\ngetattr(other, name)\n",
        "from korapy import {m}\nother._git()\n",
    )

    def test_drive_imports_sees_every_import_form(self):
        for source in (
            "import korapy.drive\n",
            "import korapy.drive as d\n",
            "from korapy import drive\n",
            "from korapy import drive as d\n",
            "from korapy.drive import run\n",
            "from . import drive\n",
            "from . import drive as d\n",
            "from .drive import run\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.uses(drive_imports, source), [1])

    def test_drive_imports_passes_other_modules(self):
        for source in (
            "import korapy.drivestate\n",
            "from korapy import drivestate as drive\n",
            "from korapy.drivestate import drive_dir\n",
            "from . import drivestate\n",
            "from .drivestate import drive_dir\n",
            "from other import drive\n",
        ):
            with self.subTest(source=source):
                self.assertEqual(self.uses(drive_imports, source), [])

    def test_private_uses_flags_every_private_shape(self):
        for module, finder in (("syncli", private_syncli_uses), ("drive", private_drive_uses)):
            for shape in self.PRIVATE_SHAPES:
                source = shape.format(m=module)
                with self.subTest(source=source):
                    self.assertEqual(self.uses(finder, source), [source.count("\n")])

    def test_private_uses_passes_public_shapes(self):
        for module, finder in (("syncli", private_syncli_uses), ("drive", private_drive_uses)):
            for shape in self.PUBLIC_SHAPES:
                source = shape.format(m=module)
                with self.subTest(source=source):
                    self.assertEqual(self.uses(finder, source), [])

    def test_reponame_uses_the_public_map_names(self):
        from korapy import repomaps, reponame

        self.assertIs(reponame.is_project_maps, repomaps.is_project_maps)
        self.assertIs(reponame.project_tracker_key, repomaps.project_tracker_key)

    def test_drive_reexports_the_same_state_objects(self):
        from korapy import drive, drivestate

        for name in DRIVESTATE_NAMES:
            with self.subTest(name=name):
                self.assertIs(getattr(drive, name), getattr(drivestate, name))

    def test_drive_reexports_the_same_map_objects(self):
        from korapy import drive, repomaps

        for name in REPOMAPS_NAMES:
            with self.subTest(name=name):
                self.assertIs(getattr(drive, name), getattr(repomaps, name))

    def test_drive_uses_the_bare_resolved_entries_spelling(self):
        tree = ast.parse((SRC / "drive.py").read_text(encoding="utf-8"))
        hits = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "repomaps"
            and node.func.attr == "resolved_entries"
        ]
        self.assertEqual(hits, [])

    def test_repomaps_takes_the_public_git_runner(self):
        from korapy import syncli

        self.assertTrue(callable(syncli.git))
        self.assertFalse(hasattr(syncli, "_git"))
        for path in sorted(SRC.rglob("*.py")):
            if path.name == "syncli.py":
                continue
            with self.subTest(module=str(path.relative_to(SRC))):
                self.assertEqual(private_syncli_uses(path), [])

    def test_pass_reads_the_canonical_day_string(self):
        from korapy import drive

        for name in (
            "_day_string",
            "_is_project_maps",
            "_tracker_key",
            "_project_tracker_key",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(drive, name))
        self.assertFalse(hasattr(drive, "_flock"))
        tree = ast.parse((SRC / "drive.py").read_text(encoding="utf-8"))
        forks = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Name)
            and node.id == "_day_string"
            and isinstance(node.ctx, ast.Load)
        ]
        self.assertEqual(forks, [])


if __name__ == "__main__":
    unittest.main()
