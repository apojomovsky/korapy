"""Descriptor and SQLite URI safety: one helper each in `korapy.paths`.

A raising `os.fdopen` leaves its descriptor open, and a bare
`file:{path}?mode=ro` misreads a `?`, `#` or `%` in the path. Each fact
has one resolver, and the source scans here refuse a second one.
"""

import ast
import contextlib
import os
import pathlib
import sqlite3
import tempfile
import unittest
from unittest import mock

from korapy import board, coord, decision, hub, new, paths, reviewrecord, serve, uireview, wake
from tests import support

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "korapy"

HEAD = "a" * 40

#: Names that a bare SQLite URI misreads, or that a careless quoter breaks.
ODD_NAMES = (
    "with space.sqlite",
    "percent%41.sqlite",
    "query?mode=rwc.sqlite",
    "hash#fragment.sqlite",
    "unicod\u00e9-\u2603.sqlite",
    "single'quote.sqlite",
    'double"quote.sqlite',
    "amp&plus+.sqlite",
)


def _fdopen_lines(tree):
    """Lines naming `os.fdopen`: an attribute read or a `from os` import."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if (isinstance(node, ast.Attribute) and node.attr == "fdopen")
        or (
            isinstance(node, ast.ImportFrom)
            and node.module == "os"
            and any(alias.name == "fdopen" for alias in node.names)
        )
    ]


def _uri_literal_lines(tree):
    """Lines holding a string (or f-string part) that spells a `mode=ro` URI."""
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.endswith("?mode=ro")
    ]


def _files_with(finder):
    """The source files, relative to the package, where `finder` hits, once per hit."""
    return [
        path.relative_to(SRC).as_posix()
        for path in sorted(SRC.rglob("*.py"))
        for _ in finder(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    ]


class OneResolver(unittest.TestCase):
    def test_only_the_helper_calls_fdopen(self):
        self.assertEqual(_files_with(_fdopen_lines), ["paths.py"])

    def test_only_the_helper_spells_a_read_only_uri(self):
        self.assertEqual(_files_with(_uri_literal_lines), ["paths.py"])

    def test_the_scans_flag_each_bare_spelling(self):
        for source in (
            "with os.fdopen(fd, 'w') as handle: pass",
            "from os import fdopen",
            "from os import fdopen as wrap",
        ):
            with self.subTest(source=source):
                self.assertEqual(_fdopen_lines(ast.parse(source)), [1])
        self.assertEqual(_uri_literal_lines(ast.parse('uri = f"file:{path}?mode=ro"')), [1])


class OpenFd(unittest.TestCase):
    def setUp(self):
        self.root = support.tmp_dir(self).name

    def test_the_handle_owns_the_descriptor(self):
        target = os.path.join(self.root, "out")
        fd = os.open(target, os.O_CREAT | os.O_WRONLY, paths.FILE_MODE)
        with paths.open_fd(fd, "w", encoding="utf-8") as handle:
            handle.write("\u2603")
        with self.assertRaises(OSError):
            os.fstat(fd)
        with open(target, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "\u2603")

    def test_a_failing_close_never_hides_the_first_error(self):
        with (
            mock.patch("os.fdopen", side_effect=OSError("fd table full")),
            mock.patch("os.close", side_effect=OSError("close busy")) as close,
        ):
            with self.assertRaisesRegex(OSError, "fd table full"):
                paths.open_fd(99, "w")
        close.assert_called_once_with(99)

    def test_every_site_closes_its_descriptor_when_fdopen_raises(self):
        sites = {
            "paths": lambda root: paths.atomic_write_text(os.path.join(root, "s.json"), "{}"),
            "serve": lambda root: serve.mint_token(os.path.join(root, "token")),
            "new": lambda root: new._write_file(root, "file.txt", b"x"),
            "decision": lambda root: decision._write_file(os.path.join(root, "d.md"), "x"),
            "coord": lambda root: coord._write_lease({}, root),
            "wake": lambda root: wake._write_state({}, root),
            "reviewrecord": lambda root: reviewrecord.write_record(
                "demo", 1, HEAD, "reviewer-1", "approve", "author-1", sessions_root=root
            ),
            "uireview": lambda root: uireview.write_record(
                "demo", 1, HEAD, env={"KORAPY_STATE": root}
            ),
        }
        for name, write in sites.items():
            with self.subTest(site=name):
                seen = []

                def failing(fd, *args, **kwargs):
                    os.fstat(fd)  # open when handed over
                    seen.append(fd)
                    raise OSError("fd table full")

                with tempfile.TemporaryDirectory(prefix="korapy-fd-") as root:
                    with mock.patch("os.fdopen", failing):
                        with self.assertRaisesRegex(Exception, "fd table full"):
                            write(root)
                    self.assertEqual(len(seen), 1)
                    with self.assertRaises(OSError):
                        os.fstat(seen[0])


class ReadOnlyUri(unittest.TestCase):
    def setUp(self):
        self.root = support.tmp_dir(self).name

    def _database(self, path):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE marker(id INTEGER)")
            conn.commit()

    def _tables(self, path):
        uri = paths.sqlite_read_only_uri(path)
        with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
            return [row[0] for row in conn.execute("SELECT name FROM sqlite_master")]

    def test_odd_paths_open_literally_and_read_only(self):
        for name in ODD_NAMES:
            with self.subTest(name=name):
                path = os.path.join(self.root, name)
                self._database(path)
                self.assertEqual(self._tables(path), ["marker"])
                uri = paths.sqlite_read_only_uri(path)
                with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                    with self.assertRaises(sqlite3.OperationalError):
                        conn.execute("CREATE TABLE other(id INTEGER)")

    def test_a_doubled_leading_slash_is_no_authority(self):
        path = os.path.join(self.root, "db.sqlite")
        self._database(path)
        self.assertEqual(self._tables("/" + path), ["marker"])

    def test_a_relative_path_stays_relative(self):
        path = os.path.join(self.root, "odd?#.sqlite")
        self._database(path)
        self.assertEqual(self._tables(os.path.relpath(path)), ["marker"])

    def test_a_missing_file_is_never_created(self):
        for name in ODD_NAMES:
            with self.subTest(name=name):
                with self.assertRaises(sqlite3.OperationalError):
                    self._tables(os.path.join(self.root, name))
        self.assertEqual(os.listdir(self.root), [])

    def test_the_backup_probe_reads_odd_paths(self):
        for name in ODD_NAMES:
            with self.subTest(name=name):
                path = os.path.join(self.root, name)
                self._database(path)
                self.assertTrue(board._backup_candidate_is_database(path))
                with open(path, "wb") as handle:
                    handle.write(b"partial" * 200)
                self.assertFalse(board._backup_candidate_is_database(path))

    def test_the_hub_backup_copies_odd_paths(self):
        for name in ODD_NAMES:
            with self.subTest(name=name):
                source = os.path.join(self.root, name)
                self._database(source)
                dest = os.path.join(self.root, "copy", name)
                self.assertEqual(hub.backup_hub(source, dest), dest)
                self.assertEqual(self._tables(dest), ["marker"])


if __name__ == "__main__":
    unittest.main()
