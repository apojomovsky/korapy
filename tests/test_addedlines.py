"""The one parser of a unified diff's added lines, on text and on real git."""

import os
import subprocess
import tempfile
import unittest

from korapy import addedlines, gitrun
from tests.test_gitrun import NOT_NEWLINES
from tests.test_hooks import clean_env

HEAD = "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"

#: Content that prints in a diff like a line of the diff's own structure.
LOOKALIKES = (
    "++ x",
    "++ b/other.txt",
    "++",
    "+",
    "-- x",
    "-- a/other.txt",
    "@@ -1 +90 @@",
    "diff --git a/x b/x",
    "\\ No newline at end of file",
    "Binary files a/x and b/x differ",
    "",
    " ",
)


#: Bytes with what every real image or object file has: a NUL, and bytes that
#: are not UTF-8.
BLOB = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xd8\n"

#: Each way a readable file is binary to git: the `.gitattributes` line, the
#: git config, and the start of the file.
BINARY_LOOKING = {
    "a NUL byte": ("", (), b"\x00\n"),
    "-diff": ("*.md -diff\n", (), b"\n"),
    "binary": ("*.md binary\n", (), b"\n"),
    "a binary driver": ("*.md diff=bin\n", ("diff.bin.binary", "true"), b"\n"),
    "core.bigFileThreshold": ("", ("core.bigFileThreshold", "1"), b"\n"),
}


def rows(diff):
    return [tuple(row) for row in addedlines.added_lines(diff)]


class AddedLinesTest(unittest.TestCase):
    def test_content_that_looks_like_structure_is_content(self):
        for text in LOOKALIKES:
            diff = f"{HEAD}@@ -3,2 +3,3 @@ def f():\n-{text}\n {text}\n+{text}\n+next\n"
            with self.subTest(text=text):
                self.assertEqual(rows(diff), [("a.txt", 4, text), ("a.txt", 5, "next")])

    def test_each_file_and_hunk_restarts_the_count(self):
        diff = (
            f"{HEAD}@@ -1 +1 @@\n--- old\n+++ new\n@@ -9,0 +10 @@\n+ten\n"
            "diff --git a/b.txt b/b.txt\n--- a/b.txt\n+++ b/b.txt\n@@ -0,0 +7 @@\n+seven\n"
        )
        self.assertEqual(
            rows(diff), [("a.txt", 1, "++ new"), ("a.txt", 10, "ten"), ("b.txt", 7, "seven")]
        )

    def test_an_empty_context_line_without_its_space_counts(self):
        # diff.suppressBlankEmpty prints it that way.
        self.assertEqual(rows(f"{HEAD}@@ -1,2 +1,3 @@\n\n x\n+y\n"), [("a.txt", 3, "y")])

    def test_a_no_newline_marker_is_not_a_line(self):
        mark = "\\ No newline at end of file\n"
        diff = f"{HEAD}@@ -1 +1,2 @@\n-a\n{mark}+a\n+b\n{mark}"
        self.assertEqual(rows(diff), [("a.txt", 1, "a"), ("a.txt", 2, "b")])

    def test_an_added_line_nobody_can_place_is_still_yielded(self):
        self.assertEqual(rows("@@ -0,0 +1 @@\n+x\n"), [(None, 1, "x")])
        self.assertEqual(rows("+x\n"), [(None, 0, "x")])
        self.assertEqual(rows("diff --git a/a b/a\n+x\n"), [(None, 0, "x")])

    def test_the_path_of_one_file_never_names_the_next(self):
        diff = f"{HEAD}@@ -0,0 +1 @@\n+x\ndiff --git a/b b/b\n@@ -0,0 +1 @@\n+y\n"
        self.assertEqual(rows(diff), [("a.txt", 1, "x"), (None, 1, "y")])

    def test_where_names_the_path_and_line(self):
        self.assertEqual(addedlines.Added("a b.txt", 3, "x").where, "a b.txt:3")
        self.assertEqual(addedlines.Added(None, 3, "x").where, "unknown:3")


class RealGitTest(unittest.TestCase):
    """The parser over what git prints for a temporary repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-added-")
        self.addCleanup(tmp.cleanup)
        self.repo = tmp.name
        self.env = clean_env()
        self.git("init", "-q", "-b", "master")

    def git(self, *args):
        proc = subprocess.run(["git", *args], cwd=self.repo, capture_output=True, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def write(self, name, data):
        with open(os.path.join(os.fsencode(self.repo), os.fsencode(name)), "wb") as handle:
            handle.write(data)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "chore: x")

    def staged(self, *flags):
        self.git("add", "-A")
        args = [*addedlines.DIFF_ARGV, "--cached", *flags]
        proc = gitrun.run(args, self.repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return rows(proc.stdout)

    def test_every_lookalike_is_read_at_its_line(self):
        self.write("a.txt", b"one\n-- gone\ntwo\n")
        self.commit()
        self.write("a.txt", "\n".join(["one", *LOOKALIKES, "two", ""]).encode())
        expected = [("a.txt", n, text) for n, text in enumerate(LOOKALIKES, 2)]
        for flags in ((), ("-U0",), ("-U1",)):
            with self.subTest(flags=flags):
                self.assertEqual(self.staged(*flags), expected)

    def test_a_separator_or_crlf_ends_no_line_early(self):
        texts = [f"++ {char}++ x" for char in NOT_NEWLINES]
        self.write("a.txt", "".join(f"{text}\r\n" for text in texts).encode())
        self.assertEqual(self.staged(), [("a.txt", n, text) for n, text in enumerate(texts, 1)])

    def test_the_real_name_is_reported(self):
        names = {
            "a b.txt": "a b.txt",
            " edge ": " edge ",
            'q"uo\\te.txt': 'q"uo\\te.txt',
            "caf\u00e9.py": "caf\u00e9.py",
            "caf\u00e9 b.py": "caf\u00e9 b.py",
            "b": "b",
            # A control character stays escaped: a report line stays whole.
            "new\nline\t.py": "new\\nline\\t.py",
            "bell\x01.py": "bell\\001.py",
        }
        for name in names:
            self.write(name, b"++ x\n")
        os.mkdir(os.path.join(self.repo, "dir"))
        self.write("dir/b c", b"++ x\n")
        expected = sorted([*names.values(), "dir/b c"])
        for quote in ("true", "false"):
            self.git("config", "core.quotePath", quote)
            with self.subTest(quote=quote):
                found = self.staged()
                self.assertEqual(sorted(path for path, _, _ in found), expected)
                self.assertEqual({row[1:] for row in found}, {(1, "++ x")})

    def test_a_name_that_is_not_utf8_is_still_read(self):
        self.write(b"caf\xe9.py", b"++ x\n")
        self.assertEqual(self.staged(), [("caf\ufffd.py", 1, "++ x")])

    def test_the_users_diff_config_changes_nothing(self):
        self.write("a.txt", b"one\n\ntwo\n")
        self.commit()
        self.write("a.txt", b"one\n\n++ x\ntwo\n")
        for key, value in (
            ("diff.noprefix", "true"),
            ("diff.mnemonicPrefix", "true"),
            ("diff.suppressBlankEmpty", "true"),
            ("color.ui", "always"),
            ("diff.interHunkContext", "9"),
            ("diff.external", "false"),
        ):
            self.git("config", key, value)
            with self.subTest(key=key):
                self.assertEqual(self.staged(), [("a.txt", 3, "++ x")])
            self.git("config", "--unset", key)

    def test_a_textconv_driver_hides_nothing(self):
        self.git("config", "diff.conv.textconv", "true")
        self.write(".gitattributes", b"*.txt diff=conv\n")
        self.commit()
        self.write("a.txt", b"++ x\n")
        self.assertEqual(self.staged(), [("a.txt", 1, "++ x")])

    def test_a_subdirectory_with_relative_diffs_sees_the_whole_tree(self):
        self.git("config", "diff.relative", "true")
        self.write("a.txt", b"++ x\n")
        self.git("add", "-A")
        os.mkdir(os.path.join(self.repo, "sub"))
        args = [*addedlines.DIFF_ARGV, "--cached"]
        proc = gitrun.run(args, os.path.join(self.repo, "sub"))
        self.assertEqual(rows(proc.stdout), [("a.txt", 1, "++ x")])

    def test_changes_without_added_lines_do_not_disturb_the_next_file(self):
        self.write("bin", b"\x00one\n")
        self.write("gone", b"-- x\n++ x\n")
        self.write("mode", b"same\n")
        self.write("old", b"moved\n" * 9)
        self.write("tail", b"a")
        self.commit()
        self.write("bin", b"\x00two\n")
        self.write("empty", b"")
        os.remove(os.path.join(self.repo, "gone"))
        os.chmod(os.path.join(self.repo, "mode"), 0o755)
        os.rename(os.path.join(self.repo, "old"), os.path.join(self.repo, "renamed"))
        self.write("tail", b"a\n++ b")
        self.write("z", b"++ z\n")
        expected = [
            ("bin", 1, "\x00two"),
            ("tail", 1, "a"),
            ("tail", 2, "++ b"),
            ("z", 1, "++ z"),
        ]
        for flags in (("-M",), ("-M", "-U0")):
            with self.subTest(flags=flags):
                self.assertEqual(self.staged(*flags), expected)

    def test_a_file_git_treats_as_binary_is_read(self):
        for name, (attributes, config, start) in BINARY_LOOKING.items():
            with self.subTest(name=name):
                self.write(".gitattributes", attributes.encode())
                self.write("a.md", start)
                self.commit()
                if config:
                    self.git("config", *config)
                self.write("a.md", start + b"++ x\n")
                self.assertEqual(self.staged("-U0"), [("a.md", 2, "++ x")])
                if config:
                    self.git("config", "--unset", config[0])

    def test_a_blob_is_read_when_it_changes_and_not_when_it_moves_or_goes(self):
        self.write("blob", BLOB * 20 + b"old\n")
        self.commit()
        self.write("blob", BLOB * 20 + b"new\n")
        self.assertEqual([text for _, _, text in self.staged()], ["new"])
        self.commit()
        os.rename(os.path.join(self.repo, "blob"), os.path.join(self.repo, "moved"))
        self.assertEqual(self.staged("-M"), [])
        self.commit()
        os.remove(os.path.join(self.repo, "moved"))
        self.assertEqual(self.staged(), [])


class TextLinesTest(unittest.TestCase):
    @staticmethod
    def file(name, *lines):
        head = f"diff --git a/{name} b/{name}\n--- /dev/null\n+++ b/{name}\n"
        return f"{head}@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)

    def text(self, diff):
        return [added.where for added in addedlines.text_lines(diff)]

    def test_only_a_nul_and_undecodable_bytes_make_a_file_binary(self):
        bad = gitrun.UNDECODABLE
        for lines, kept in (
            (("a", "b"), True),
            (("\0", "b"), True),
            ((bad, "b"), True),
            (("\0", bad), False),
            ((f"\0{bad}", "b"), False),
        ):
            with self.subTest(lines=lines):
                expected = ["f:1", "f:2"][: len(lines)] if kept else []
                self.assertEqual(self.text(self.file("f", *lines)), expected)

    def test_a_binary_file_says_nothing_about_its_neighbours(self):
        blob = self.file("same", f"\0{gitrun.UNDECODABLE}")
        diff = self.file("same", "a") + blob + self.file("same", "b") + self.file("z", "\0")
        self.assertEqual(self.text(diff), ["same:1", "same:1", "z:1"])

    def test_every_added_line_is_in_one_file_group(self):
        diff = self.file("a", "x", "y") + self.file("b", "z")
        groups = [[line.where for line in group] for group in addedlines.added_files(diff)]
        self.assertEqual(groups, [["a:1", "a:2"], ["b:1"]])
