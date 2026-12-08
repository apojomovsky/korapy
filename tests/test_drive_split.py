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
    "production_status_inputs",
)


def module_imports_drive(name):
    """Line numbers where module `name` imports `korapy.drive` itself."""
    tree = ast.parse((SRC / f"{name}.py").read_text(encoding="utf-8"))
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "korapy.drive":
                hits.append(node.lineno)
            elif node.module == "korapy":
                hits.extend(node.lineno for alias in node.names if alias.name == "drive")
        elif isinstance(node, ast.Import):
            hits.extend(node.lineno for alias in node.names if alias.name == "korapy.drive")
    return hits


def private_syncli_uses(path):
    """Line numbers where file `path` reaches a private `syncli._` name.

    Covers the `syncli._attr` attribute form (through any import alias),
    `from ...syncli import _name` from-imports, and `getattr(syncli, "_name")`
    with a literal name.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    synclis = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "korapy":
            synclis.update(
                alias.asname or alias.name for alias in node.names if alias.name == "syncli"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "korapy.syncli":
            synclis.add("syncli")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "korapy.syncli":
                    synclis.add(alias.asname or "syncli")
    hits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in synclis
            and node.attr.startswith("_")
        ):
            hits.append(node.lineno)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module is not None
            and node.module.split(".")[-1] == "syncli"
            and any(alias.name.startswith("_") for alias in node.names)
        ):
            hits.append(node.lineno)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in synclis
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
            and node.args[1].value.startswith("_")
        ):
            hits.append(node.lineno)
    return hits


def private_drive_uses(path):
    """Line numbers where file `path` reaches a private `drive._` name."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    drives = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "korapy":
            drives.update(
                alias.asname or alias.name for alias in node.names if alias.name == "drive"
            )
        elif isinstance(node, ast.ImportFrom) and node.module == "korapy.drive":
            drives.add("drive")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "korapy.drive":
                    drives.add(alias.asname or "drive")
    hits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in drives
            and node.attr.startswith("_")
        ):
            hits.append(node.lineno)
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module == "korapy.drive"
            and any(alias.name.startswith("_") for alias in node.names)
        ):
            hits.append(node.lineno)
    return hits


class DriveSplitTest(unittest.TestCase):
    def test_read_paths_no_longer_import_drive(self):
        for name in OFF_DRIVE:
            with self.subTest(module=name):
                self.assertEqual(module_imports_drive(name), [])

    def test_no_module_imports_a_private_drive_name(self):
        for path in sorted(SRC.rglob("*.py")):
            if path.name == "drive.py":
                continue
            with self.subTest(module=str(path.relative_to(SRC))):
                self.assertEqual(private_drive_uses(path), [])

    def test_private_syncli_uses_flags_import_aliases(self):
        cases = (
            "from korapy import syncli as s\ns._git()\n",
            "import korapy.syncli as s\ns._git()\n",
            "import korapy.syncli\nsyncli._git()\n",
            "from korapy import syncli as s\ngetattr(s, '_git')\n",
            "from korapy import syncli\nsyncli._git()\n",
            "from korapy.syncli import git\nsyncli._git()\n",
            "import korapy.syncli as a\nimport korapy.syncli as b\na._git()\nb._git()\n",
        )
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tmp:
                    tmp.write(source)
                try:
                    self.assertNotEqual(private_syncli_uses(Path(tmp.name)), [])
                finally:
                    Path(tmp.name).unlink()

    def test_private_drive_uses_takes_a_path(self):
        cases = (
            "from korapy import drive as d\nd._hidden()\n",
            "import korapy.drive\ndrive._hidden()\n",
            "import korapy.drive as a\nimport korapy.drive as b\na._hidden()\nb._hidden()\n",
        )
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as tmp:
                    tmp.write(source)
                try:
                    self.assertNotEqual(private_drive_uses(Path(tmp.name)), [])
                finally:
                    Path(tmp.name).unlink()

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
