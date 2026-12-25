"""`korapy leakcheck` on real temporary repositories, and on a fake git that fails."""

import io
import json
import os
import subprocess
import tempfile
import time
import unicodedata
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import addedlines, cli, leakcli, settings
from korapy.gitenv import clean_env
from tests.test_addedlines import BINARY_LOOKING, BLOB
from tests.test_gitrun import NOT_NEWLINES, graft, stub_git

TERM = "Acme Client"

#: What `git show-ref --verify --quiet` answers for a ref that does not exist.
NO_REF = (1, b"", b"")


#: The reads of the messages: `git rev-list` lists the commits, `cat-file` prints one.
READ_NAMES = {"rev-list": "log", "cat-file": "commit"}


def read_name(args):
    """Which read of `leakcli.collect` a git argv is: the listing is a `diff` too."""
    return "paths" if "--name-status" in args else READ_NAMES.get(args[0], args[0])


def record(sha, message):
    """One commit as `git rev-list --header` prints it, NUL included (bytes)."""
    header = b"\ntree 1234\nauthor A <a@example.com> 1 +0000\ngpgsig x\n \n y\n\n"
    body = b"".join(b"    " + line + b"\n" for line in message.split(b"\n"))
    return sha + header + body + b"\x00"


def stored(log, sha):
    """The commit `sha` of a `record` listing as `git cat-file commit` prints it (bytes)."""
    (found,) = [entry for entry in log.split(b"\x00") if entry.startswith(sha.encode() + b"\n")]
    header, blank, message = found.partition(b"\n")[2].partition(b"\n\n")
    lines = message.split(b"\n")
    return header + blank + b"\n".join(line.removeprefix(b"    ") for line in lines)


class RepoCase(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in [n for n in os.environ if n.startswith("GIT_")]:
            del os.environ[name]
        os.environ.pop("BASE_REF", None)
        tmp = tempfile.TemporaryDirectory(prefix="korapy-leakcheck-")
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.config = os.path.join(self.tmp, "config")
        os.makedirs(self.config)
        os.environ["KORAPY_CONFIG"] = self.config
        for setting in settings.REGISTRY.values():
            os.environ.pop(setting.env, None)
        host = mock.patch.object(leakcli, "_hostname", return_value="host-1.example.com")
        host.start()
        self.addCleanup(host.stop)
        home = mock.patch.object(leakcli, "_homedir", return_value="/users/someone")
        home.start()
        self.addCleanup(home.stop)
        self.repo = os.path.join(self.tmp, "clone")
        os.makedirs(self.repo)
        self.git("init", "-q", "-b", "master")
        self.write("work.txt", "ordinary work\n")
        self.git("add", "-A")
        self.commit("base commit")
        self.base = self.rev("HEAD")

    def git(self, *args, cwd=None):
        subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            check=True,
            capture_output=True,
            text=True,
            env=clean_env(),
        )

    def rev(self, ref):
        proc = subprocess.run(
            ["git", "rev-parse", ref],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        return proc.stdout.strip()

    def commit(self, msg, cwd=None):
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg, cwd=cwd)

    def commit_empty(self, msg):
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        self.git(*ident, "commit", "-q", "--allow-empty", "-m", msg)

    def write(self, rel, text, root=None):
        with open(os.path.join(root or self.repo, rel), "w", encoding="utf-8") as handle:
            handle.write(text)

    def make_ops(self, text):
        ops = os.path.join(self.tmp, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        return ops

    def make_registered(self, private_text):
        """An ops root registered for the clone, holding `private_text`."""
        from korapy import projects

        ops = self.make_ops(f'[[repo]]\nname = "app"\nclone.path = "{self.repo}"\n\n{private_text}')
        directory = projects.projects_dir()
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "demo.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'name = "demo"\nunit_prefix = "demo-agent"\nroot = "{ops}"\n')
        return ops

    def run_cli(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        previous = os.getcwd()
        os.chdir(cwd or self.repo)
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["leakcheck", *argv])
        finally:
            os.chdir(previous)
        return code, out.getvalue(), err.getvalue()


class VerbTest(RepoCase):
    def test_a_commit_with_a_term_exits_1_and_prints_the_term(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        self.write("work.txt", "ordinary work\nAcme Client plans\n")
        self.git("add", "-A")
        self.commit("land Acme Client work")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual(code, 1)
        self.assertIn(TERM, out)
        self.assertIn("commit ", out)
        self.assertIn("korapy.toml", out)

    def test_the_users_diff_config_hides_no_added_line(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        os.makedirs(os.path.join(self.repo, "sub"))
        self.write(".gitattributes", "*.md diff=conv\n")
        self.write("notes.md", "Acme Client plans\n")
        self.git("add", "-A")
        self.commit("more ordinary work")
        for key, value in (
            ("diff.conv.textconv", "true"),
            ("diff.external", "true"),
            ("diff.relative", "true"),
        ):
            self.git("config", key, value)
            for cwd in (self.repo, os.path.join(self.repo, "sub")):
                with self.subTest(key=key, cwd=os.path.basename(cwd)):
                    code, out, err = self.run_cli("--ops", ops, "--base", self.base, cwd=cwd)
                    self.assertEqual((code, err), (1, ""))
                    self.assertIn("diff notes.md:1: Acme Client", out)
            self.git("config", "--unset", key)

    def test_a_term_in_a_message_is_found_whatever_the_output_encoding(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        self.commit_empty("land Acme Client work")
        for encoding in ("UTF-16", "IBM037"):
            self.git("config", "i18n.logOutputEncoding", encoding)
            with self.subTest(encoding=encoding):
                code, out, err = self.run_cli("--ops", ops, "--base", self.base)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("land Acme Client work", out)

    def land_bytes(self, message, encoding):
        """Commit the bytes `message` under a header that names `encoding`."""
        path = os.path.join(self.tmp, "message")
        with open(path, "wb") as handle:
            handle.write(message)
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        named = ("-c", f"i18n.commitEncoding={encoding}")
        self.git(*ident, *named, "commit", "-q", "--allow-empty", "-F", path)

    def test_a_term_in_a_message_is_found_whatever_encoding_the_commit_names(self):
        ascii_term, accented = "Acme Client", "Caf\u00e9 Client"
        ops = self.make_ops(f'[private]\nterms = ["{ascii_term}", "{accented}"]\n')
        for encoding, term, codec in (
            # A wrong name: only the bytes hold the term.
            ("IBM037", ascii_term, "utf-8"),
            ("UTF-16", ascii_term, "utf-8"),
            ("IBM037", accented, "utf-8"),
            ("ISO-8859-1", accented, "utf-8"),
            ("no-such-encoding", accented, "utf-8"),
            # The right name: only git's conversion holds it.
            ("IBM037", ascii_term, "cp037"),
            ("IBM037", accented, "cp037"),
            ("ISO-8859-1", accented, "latin-1"),
        ):
            for text in (f"land {term} work", f"ordinary work\n\nfor {term}"):
                with self.subTest(encoding=encoding, term=ascii(term), codec=codec, text=text[:4]):
                    base = self.rev("HEAD")
                    self.land_bytes(text.encode(codec), encoding)
                    code, out, err = self.run_cli("--ops", ops, "--base", base)
                    self.assertEqual((code, err), (1, ""))
                    where = f"commit {self.rev('HEAD')[:8]}"
                    self.assertEqual(out.splitlines()[::2], [f"{where}: {term} (korapy.toml)"])

    def test_a_named_legacy_encoding_is_neither_a_hit_nor_a_doubt(self):
        ops = self.make_ops('[private]\nterms = ["Caf\u00e9"]\n')
        self.land_bytes("a caf\u00e8".encode("latin-1"), "ISO-8859-1")
        self.assertEqual(self.run_cli("--ops", ops, "--base", self.base), (0, "", ""))

    def test_the_header_of_a_commit_is_not_its_message(self):
        ops = self.make_ops('[private]\nterms = ["ISO-8859-1", "t@t", "    x"]\n')
        self.land_bytes(b"x\n\nx", "ISO-8859-1")
        self.commit_empty("x")
        self.assertEqual(self.run_cli("--ops", ops, "--base", self.base), (0, "", ""))

    def land_object(self, kind, content):
        """Write `content` (bytes) as a git object by hand; returns its name."""
        path = os.path.join(self.tmp, "object")
        with open(path, "wb") as handle:
            handle.write(content)
        proc = subprocess.run(
            ["git", "hash-object", "-t", kind, "-w", "--literally", path],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
            env=clean_env(),
        )
        return proc.stdout.strip()

    def land_nul(self, message, header=b""):
        """Check out a commit on the base whose message git's own commit refuses."""
        who = b"t <t@t> 1 +0000"
        lines = (
            b"tree " + self.rev(f"{self.base}^{{tree}}").encode(),
            b"parent " + self.base.encode(),
            b"author " + who,
            b"committer " + who + header,
        )
        sha = self.land_object("commit", b"\n".join(lines) + b"\n\n" + message)
        self.git("checkout", "-q", "-B", "work", sha)

    def test_a_term_after_a_nul_in_a_message_is_found(self):
        ops = self.make_ops('[private]\nterms = ["example-term"]\n')
        for message in (
            b"work\x00example-term",
            b"work\n\nmore\x00\n\nfor example-term\n",
            b"\x00\x00example-term\x00",
            "for example-term".encode("utf-16-le"),
        ):
            with self.subTest(message=message):
                self.land_nul(message)
                code, out, err = self.run_cli("--ops", ops, "--base", self.base)
                self.assertEqual((code, err), (1, ""))
                where = f"commit {self.rev('HEAD')[:8]}"
                self.assertEqual(out.splitlines()[::2], [f"{where}: example-term (korapy.toml)"])

    def test_text_after_a_nul_that_may_hide_a_term_is_exit_4(self):
        ops = self.make_ops('[private]\nterms = ["Caf\u00e9"]\n')
        header = b"\nencoding ISO-8859-1"
        self.land_nul(b"work\x00" + "Caf\u00e9".encode("latin-1"), header)
        code, out, err = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual((code, out), (4, ""))
        self.assertIn("cannot scan: undecodable bytes or NULs", err)

    def test_text_after_a_nul_without_a_term_is_clean(self):
        ops = self.make_ops('[private]\nterms = ["example-term", "t@t"]\n')
        self.land_nul(b"work\x00more work")
        self.assertEqual(self.run_cli("--ops", ops, "--base", self.base), (0, "", ""))

    #: Two lines of an encoded signature; `Zq7Xw` stands for a term they hold by chance.
    ENCODED = "Zq7Xw" * 12 + "\n" + "Zq7Xw" * 12

    def signed_tag(self, message, name="v1", comment="none"):
        """A tag object of `side` with a made-up signature: git checks nothing."""
        tag = (
            f"object {self.rev('side')}\ntype commit\ntag {name}\n"
            f"tagger Tag Maker <maker@example.com> 1 +0000\n\n{message}\n"
            f"-----BEGIN PGP SIGNATURE-----\nComment: {comment}\n\n{self.ENCODED}\n=ab12\n"
            "-----END PGP SIGNATURE-----\n"
        )
        return self.land_object("tag", tag.encode())

    def merge_tag(self, message, **tag):
        """Merge a signed tag of a new commit: git copies the tag into the merge."""
        self.git("checkout", "-q", "-B", "side", self.base)
        self.commit_empty("side work")
        self.git("update-ref", "refs/tags/v1", self.signed_tag(message, **tag))
        self.git("checkout", "-q", "-B", "work", self.base)
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        self.git(*ident, "merge", "-q", "--no-ff", "-m", "ordinary merge", "v1")

    def test_a_term_in_a_merged_signed_tag_is_found(self):
        ops = self.make_ops('[private]\nterms = ["example-term"]\n')
        for tag in (
            {"message": "release for example-term"},
            {"message": "release\n\nnotes\n\n  for example-term"},
            {"message": "release", "name": "v1-example-term"},
            {"message": "release", "comment": "example-term"},
        ):
            with self.subTest(tag=tag):
                self.merge_tag(**tag)
                code, out, err = self.run_cli("--ops", ops, "--base", self.base)
                self.assertEqual((code, err), (1, ""))
                where = f"commit {self.rev('HEAD')[:8]}"
                self.assertEqual(out.splitlines()[::2], [f"{where}: example-term (korapy.toml)"])

    #: A term inside a line long enough to be one of an encoded signature.
    LONG = "abcd" * 6 + "exampleterm" + "abcd" * 6

    def test_a_long_line_outside_a_signature_is_scanned(self):
        ops = self.make_ops('[private]\nterms = ["exampleterm"]\n')
        begin, end = "-----BEGIN {}-----", "-----END {}-----"
        for name, lines in (
            ("no block", [self.LONG]),
            ("another block", [begin.format("NOTE"), self.LONG, end.format("NOTE")]),
            ("no end", [begin.format("PGP SIGNATURE"), self.LONG]),
            ("another end", [begin.format("SSH SIGNATURE"), self.LONG, end.format("NOTE")]),
            (
                "another start",
                [
                    *(begin.format("PGP SIGNATURE"), self.LONG),
                    *(begin.format("NOTE"), end.format("PGP SIGNATURE")),
                ],
            ),
            ("past the end", [begin.format("NOTE"), end.format("NOTE"), self.LONG]),
        ):
            with self.subTest(name=name):
                self.merge_tag("\n".join(["release", "", *lines]))
                code, out, err = self.run_cli("--ops", ops, "--base", self.base)
                self.assertEqual((code, err), (1, ""))
                self.assertIn(": exampleterm (korapy.toml)", out)

    def test_the_encoded_lines_of_each_kind_of_signature_are_left_out(self):
        for kind in ("PGP SIGNATURE", "SSH SIGNATURE", "SIGNED MESSAGE"):
            block = f"-----BEGIN {kind}-----\n{self.LONG}\nshort\n-----END {kind}-----"
            with self.subTest(kind=kind):
                left = leakcli._without_signature(f"release\n{block}\n{self.LONG}")
                self.assertEqual(left, f"release\n{block.replace(self.LONG, '')}\n{self.LONG}")

    def test_many_signatures_without_an_end_are_read_fast(self):
        message = "-----BEGIN PGP SIGNATURE-----\n" * 8000
        start = time.process_time()
        self.assertEqual(leakcli._without_signature(message), message)
        self.assertLess(time.process_time() - start, 1)

    def test_a_term_in_the_second_merged_tag_is_found(self):
        ops = self.make_ops('[private]\nterms = ["example-term"]\n')
        self.merge_tag("release")
        self.git("checkout", "-q", "-B", "side", self.base)
        self.commit_empty("other side work")
        tag = self.signed_tag("release for example-term", name="v2")
        self.git("update-ref", "refs/tags/v2", tag)
        self.git("checkout", "-q", "-B", "work", self.base)
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        self.git(*ident, "merge", "-q", "--no-ff", "-m", "ordinary merge", "v1", "v2")
        code, out, err = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"commit {self.rev('HEAD')[:8]}: example-term", out)

    def test_a_non_ascii_term_in_a_merged_tag_is_found_whatever_the_commit_names(self):
        ops = self.make_ops('[private]\nterms = ["Caf\u00e9"]\n')
        for encoding in ("UTF-8", "ISO-8859-1", "UTF-16"):
            self.git("config", "i18n.commitEncoding", encoding)
            with self.subTest(encoding=encoding):
                self.merge_tag("for Caf\u00e9")
                code, _, err = self.run_cli("--ops", ops, "--base", self.base)
                self.assertEqual((code, err), (1, ""))

    def test_the_header_and_the_signature_of_a_merged_tag_are_not_its_message(self):
        terms = '"maker@example.com", "type commit", "Zq7Xw", "t@t"'
        ops = self.make_ops(f"[private]\nterms = [{terms}]\n")
        self.merge_tag("release")
        self.assertEqual(self.run_cli("--ops", ops, "--base", self.base), (0, "", ""))

    def test_a_non_ascii_term_is_found_in_either_unicode_form(self):
        for form in ("NFC", "NFD"):
            term = unicodedata.normalize(form, "Caf\u00e9")
            ops = self.make_ops(f'[private]\nterms = ["{term}"]\n')
            for other in ("NFC", "NFD"):
                text = unicodedata.normalize(other, "x-CAF\u00c9-y")
                with self.subTest(term=form, text=other):
                    base = self.rev("HEAD")
                    self.git("checkout", "-q", "-b", f"{form}-{other}-{text}")
                    self.write(f"{form}{other}{text}", text)
                    self.write("body.md", text)
                    self.git("add", "-A")
                    self.commit(text)
                    argv = ("--ops", ops, "--base", base, "--body", "body.md", "--json")
                    code, out, err = self.run_cli(*argv)
                    self.assertEqual((code, err), (1, ""))
                    found = [hit["where"].split()[0] for hit in json.loads(out)["findings"]]
                    for where in ("commit", "branch", "diff", "path", "body"):
                        self.assertIn(where, found)

    def test_a_line_in_a_copied_file_is_found_whatever_the_config(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        text = "Acme Client plans\n" + "ordinary\n" * 9
        self.write("notes.md", text)
        self.git("add", "-A")
        self.commit("more ordinary work")
        base = self.rev("HEAD")
        self.write("copy.md", text)
        self.write("notes.md", text + "more\n")
        self.git("add", "-A")
        self.commit("more ordinary work")
        for value in ("true", "false", "copies"):
            self.git("config", "diff.renames", value)
            with self.subTest(renames=value):
                code, out, err = self.run_cli("--ops", ops, "--base", base)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("diff copy.md:1: Acme Client", out)

    def test_the_range_diff_uses_the_shared_options(self):
        calls = []

        def git(args, cwd):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, "", "")

        leakcli.collect("main", self.repo, git=git)
        (diff,) = [args for args in calls if read_name(args) == "diff"]
        self.assertEqual(diff, [*addedlines.DIFF_ARGV, "main...HEAD", "--"])
        (paths,) = [args for args in calls if read_name(args) == "paths"]
        self.assertEqual(paths[-2:], ["main...HEAD", "--"])

    def test_a_clean_repo_exits_0(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        self.write("work.txt", "ordinary work\nmore work\n")
        self.git("add", "-A")
        self.commit("more ordinary work")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")

    def test_a_term_in_the_branch_name_is_reported(self):
        ops = self.make_ops('[private]\nterms = ["acme-client"]\n')
        self.git("checkout", "-q", "-b", "feat/acme-client-x")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual(code, 1)
        self.assertIn("branch: acme-client (korapy.toml)", out)

    def test_a_term_in_the_body_file_is_reported(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        body = os.path.join(self.tmp, "body.md")
        with open(body, "w", encoding="utf-8") as handle:
            handle.write("this ships Acme Client work\n")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base, "--body", body)
        self.assertEqual(code, 1)
        self.assertIn("body: Acme Client (korapy.toml)", out)

    def test_added_diff_lines_carry_their_path_and_line(self):
        ops = self.make_ops('[private]\npatterns = ["acme-[0-9]+"]\n')
        self.write("work.txt", "ordinary work\nticket acme-42\n")
        self.git("add", "-A")
        self.commit("ordinary follow-up")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual(code, 1)
        self.assertIn("diff work.txt:2", out)
        self.assertIn("acme-[0-9]+ (korapy.toml)", out)

    def test_real_git_output_is_scanned_past_every_separator(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        for number, char in enumerate(NOT_NEWLINES):
            with self.subTest(char=ascii(char)):
                base = self.rev("HEAD")
                with open(os.path.join(self.repo, f"f{number}.txt"), "wb") as handle:
                    handle.write(f"ok\r\nx{char}Acme Client\r\n".encode())
                self.git("add", "-A")
                self.commit(f"ordinary work\n\nx{char}Acme Client")
                self.commit_empty("ordinary work")
                code, out, err = self.run_cli("--ops", ops, "--base", base)
                self.assertEqual(code, 1, err)
                self.assertIn(f"commit {self.rev('HEAD~1')[:8]}: {TERM}", out)
                self.assertIn(f"diff f{number}.txt:2: {TERM}", out)

    def test_json_pins_the_schema(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        self.write("work.txt", "Acme Client plans\n")
        self.git("add", "-A")
        self.commit("ordinary follow-up")
        code, out, _ = self.run_cli("--ops", ops, "--base", self.base, "--json")
        self.assertEqual(code, 1)
        document = json.loads(out)
        self.assertEqual(document["schema_version"], 1)
        (finding,) = document["findings"]
        self.assertEqual(
            sorted(finding),
            ["column", "excerpt", "line", "source", "term", "where"],
        )
        self.assertEqual(finding["term"], TERM)

    def test_without_an_ops_root_only_builtins_apply_with_a_note(self):
        code, out, err = self.run_cli("--base", self.base)
        self.assertEqual(code, 0)
        self.assertEqual(out, "")
        self.assertIn("built-ins", err)

    def test_a_bad_pattern_is_exit_4_and_names_the_pattern(self):
        ops = self.make_ops('[private]\npatterns = ["acme-([0-9]+"]\n')
        code, _, err = self.run_cli("--ops", ops, "--base", self.base)
        self.assertEqual(code, 4)
        self.assertIn("acme-([0-9]+", err)

    def test_a_bad_pattern_in_the_registered_ops_file_is_exit_4(self):
        self.make_registered('[private]\npatterns = ["acme-([0-9]+"]\n')
        code, _, err = self.run_cli("--base", self.base)
        self.assertEqual(code, 4)
        self.assertIn("acme-([0-9]+", err)

    def test_a_malformed_registered_ops_file_is_exit_4(self):
        self.make_registered("[private\n")
        code, _, err = self.run_cli("--base", self.base)
        self.assertEqual(code, 4)
        self.assertIn("korapy.toml", err)

    def test_a_registered_ops_root_guards_without_ops(self):
        self.make_registered('[private]\nterms = ["Acme Client"]\n')
        self.write("work.txt", "ordinary work\nAcme Client plans\n")
        self.git("add", "-A")
        self.commit("ordinary follow-up")
        code, out, err = self.run_cli("--base", self.base)
        self.assertEqual(code, 1)
        self.assertIn("diff work.txt:2", out)
        self.assertNotIn("built-ins", err)

    def test_an_undecodable_body_file_is_exit_4(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        body = os.path.join(self.tmp, "body.md")
        with open(body, "wb") as handle:
            handle.write(b"\xff\xfe not utf-8")
        code, _, err = self.run_cli("--ops", ops, "--base", self.base, "--body", body)
        self.assertEqual(code, 4, err)
        self.assertIn("cannot read body file", err)

    def test_a_bad_base_ref_is_exit_4(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\n')
        code, _, err = self.run_cli("--ops", ops, "--base", "no-such-ref")
        self.assertEqual(code, 4, err)

    def test_an_ops_dir_without_korapy_toml_is_exit_4(self):
        empty = os.path.join(self.tmp, "empty-ops")
        os.makedirs(empty)
        code, _, err = self.run_cli("--ops", empty, "--base", self.base)
        self.assertEqual(code, 4, err)

    def test_two_registrations_for_one_clone_are_ambiguous(self):
        from korapy import projects

        self.make_registered('[private]\nterms = ["Acme Client"]\n')
        other = os.path.join(self.tmp, "ops2")
        os.makedirs(other)
        with open(os.path.join(other, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'[[repo]]\nname = "app"\nclone.path = "{self.repo}"\n')
        with open(
            os.path.join(projects.projects_dir(), "other.toml"), "w", encoding="utf-8"
        ) as handle:
            handle.write(f'name = "other"\nunit_prefix = "other-agent"\nroot = "{other}"\n')
        code, _, err = self.run_cli("--base", self.base)
        self.assertEqual(code, 4, err)
        self.assertIn("ambiguous", err)

    def test_a_worktree_subdirectory_resolves_the_registered_ops_root(self):
        self.make_registered('[private]\nterms = ["Acme Client"]\n')
        wt = os.path.join(self.tmp, "wt")
        self.git("worktree", "add", "-q", wt, "-b", "feature")
        sub = os.path.join(wt, "src", "deep")
        os.makedirs(sub)
        self.write("work.txt", "ordinary work\nAcme Client plans\n", root=wt)
        self.git("add", "-A", cwd=wt)
        self.commit("ordinary follow-up", cwd=wt)
        code, out, _ = self.run_cli("--base", self.base, cwd=sub)
        self.assertEqual(code, 1)
        self.assertIn("diff work.txt:2", out)

    def test_relative_clone_path_in_registration_resolves_from_foreign_cwd(self):
        from korapy import projects

        ops = self.make_ops(
            '[[repo]]\nname = "app"\nclone.path = "../clone"\n\n[private]\nterms = ["Acme Client"]\n'
        )
        directory = projects.projects_dir()
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "demo.toml"), "w", encoding="utf-8") as handle:
            handle.write(f'name = "demo"\nunit_prefix = "demo-agent"\nroot = "{ops}"\n')
        foreign = os.path.join(self.tmp, "elsewhere", "deep")
        os.makedirs(foreign)
        previous = os.getcwd()
        os.chdir(foreign)
        try:
            found = leakcli.find_ops_root(self.repo)
        finally:
            os.chdir(previous)
        self.assertEqual(os.path.realpath(found), os.path.realpath(ops))


class BinaryFileTest(RepoCase):
    """The verb on files git calls binary: scanned, never passed in silence."""

    def setUp(self):
        super().setUp()
        self.ops = self.make_ops('[private]\nterms = ["example-term"]\n')

    def land(self, name, data):
        with open(os.path.join(self.repo, name), "wb") as handle:
            handle.write(data)
        self.git("add", "-A")
        self.commit("ordinary work")

    def check(self, base=None):
        return self.run_cli("--ops", self.ops, "--base", base or self.base)

    def test_a_term_in_a_binary_looking_file_is_found(self):
        for name, (attributes, config, start) in BINARY_LOOKING.items():
            with self.subTest(name=name):
                self.write(".gitattributes", attributes)
                if config:
                    self.git("config", *config)
                self.land("a.md", start)
                base = self.rev("HEAD")
                self.land("a.md", start + b"for example-term\n")
                code, out, err = self.check(base)
                self.assertEqual((code, err), (1, ""))
                self.assertIn("diff a.md:2: example-term (korapy.toml)\n  for example-term\n", out)
                if config:
                    self.git("config", "--unset", config[0])

    def test_a_blob_is_clean_until_it_holds_a_term(self):
        self.land("a.png", BLOB * 50)
        self.assertEqual(self.check(), (0, "", ""))
        self.land("a.png", BLOB * 50 + b"\x00Author\x00example-term\xff\x1b[2J" + BLOB)
        code, out, err = self.check()
        self.assertEqual((code, err), (1, ""))
        self.assertIn("diff a.png:", out)
        # The excerpt never sends a control character to the terminal.
        self.assertTrue(out.replace("\n", "").isprintable(), ascii(out))
        self.assertIn("Author example-term", out)

    def test_a_term_at_the_end_of_a_large_blob_is_found(self):
        self.land("big.bin", BLOB * 150_000)
        self.assertEqual(self.check(), (0, "", ""))
        self.land("big.bin", BLOB * 150_000 + b"example-term")
        self.assertEqual(self.check()[0], 1)

    def test_a_moved_or_deleted_blob_adds_nothing(self):
        self.land("a.png", BLOB * 50 + b"example-term")
        base = self.rev("HEAD")
        self.git("mv", "a.png", "b.png")
        self.commit("ordinary work")
        self.assertEqual(self.check(base), (0, "", ""))
        self.git("rm", "-q", "b.png")
        self.commit("ordinary work")
        self.assertEqual(self.check(base), (0, "", ""))

    def test_a_term_in_utf16_or_utf32_text_is_found(self):
        for codec in ("utf-16", "utf-16-le", "utf-16-be", "utf-32"):
            with self.subTest(codec=codec):
                base = self.rev("HEAD")
                self.land(f"{codec}.txt", "one\r\nfor Example-Term\r\n".encode(codec))
                code, out, _ = self.check(base)
                self.assertEqual(code, 1)
                self.assertIn(f"diff {codec}.txt:2: example-term", out)

    def test_a_non_ascii_term_a_blob_or_utf16_may_hide_is_exit_4(self):
        # Every UTF-16 byte of this term is valid UTF-8: only the NULs betray it.
        self.make_ops('[private]\nterms = ["Za\u017c\u0142"]\n')
        for name, data in (
            ("a.png", BLOB),
            ("a.txt", "Za\u017c\u0142".encode("utf-16-le")),
        ):
            with self.subTest(name=name):
                base = self.rev("HEAD")
                self.land(name, data)
                code, out, err = self.check(base)
                self.assertEqual((code, out), (4, ""))
                self.assertIn("cannot scan: ", err)
                self.assertEqual(len(err.splitlines()), 1)


class TermRepo(RepoCase):
    """A repository checked for the one private term `example-term`."""

    FOUND = "example-term (korapy.toml)"

    def setUp(self):
        super().setUp()
        self.ops = self.make_ops('[private]\nterms = ["example-term"]\n')

    def land(self, name, data=b""):
        path = os.path.join(os.fsencode(self.repo), os.fsencode(name))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data)
        self.land_tree()

    def land_tree(self):
        self.git("add", "-A")
        self.commit("ordinary work")

    def move(self, old, new):
        os.makedirs(os.path.dirname(os.path.join(self.repo, new)), exist_ok=True)
        self.git("mv", old, new)
        self.land_tree()

    def check(self, base=None, cwd=None):
        return self.run_cli("--ops", self.ops, "--base", base or self.base, cwd=cwd)

    def check_paths(self, base, *paths):
        """The verb finds the term in exactly `paths`, and nowhere else."""
        code, out, err = self.check(base)
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(out.splitlines()[::2], [f"path {path}: {self.FOUND}" for path in paths])


class PathTest(TermRepo):
    """The verb on file paths: a term there needs no added line to leak."""

    def test_a_term_in_the_path_of_a_new_file_is_found(self):
        for name, data in (
            ("example-term/a.txt", b"ordinary\n"),
            ("example-term/empty.txt", b""),
            ("docs/Example-Term/deep/a.txt", b""),
            ("docs/x-EXAMPLE-TERM.png", b"\x89PNG\x00\xff\n"),
            ("with space/example-term b.txt", b""),
            ("caf\u00e9/example-term.txt", b""),
        ):
            with self.subTest(name=name):
                base = self.rev("HEAD")
                self.land(name, data)
                self.check_paths(base, name)

    def test_an_odd_name_is_scanned_whole_on_one_report_line(self):
        for name, shown in (
            ("one\nexample-term\ttwo", "one example-term two"),
            ('"example-term"\\', '"example-term"\\'),
            (b"\xe9example-term\xff", "\ufffdexample-term\ufffd"),
        ):
            with self.subTest(name=name):
                base = self.rev("HEAD")
                self.land(name)
                self.check_paths(base, shown)

    def test_a_term_that_spans_the_separator_is_found(self):
        self.make_ops('[private]\nterms = ["example/term"]\npatterns = ["^top/.*x$"]\n')
        self.land("an-example/term-b/a.txt")
        self.land("top/deep/x")
        code, out, err = self.check()
        self.assertEqual((code, err), (1, ""))
        self.assertIn("path an-example/term-b/a.txt: example/term (korapy.toml)", out)
        self.assertIn("path top/deep/x: ^top/.*x$ (korapy.toml)", out)

    def test_only_the_target_of_a_rename_is_scanned(self):
        self.land("clean.txt", b"ordinary\n" * 9)
        clean = self.rev("HEAD")
        self.move("clean.txt", "example-term/a.txt")
        private = self.rev("HEAD")
        self.check_paths(clean, "example-term/a.txt")
        self.move("example-term/a.txt", "clean.txt")
        self.assertEqual(self.check(private), (0, "", ""))
        # The scan is of the net diff: there and back is no change.
        self.assertEqual(self.check(clean), (0, "", ""))

    def test_a_copy_to_a_private_path_is_found_whatever_the_config(self):
        self.land("clean.txt", b"ordinary\n" * 9)
        base = self.rev("HEAD")
        self.git("config", "diff.renames", "copies")
        self.land("example-term.txt", b"ordinary\n" * 9)
        self.check_paths(base, "example-term.txt")

    def test_a_deleted_private_path_is_clean(self):
        self.land("example-term/a.txt", b"ordinary\n")
        base = self.rev("HEAD")
        self.git("rm", "-q", "example-term/a.txt")
        self.land_tree()
        self.assertEqual(self.check(base), (0, "", ""))
        # Taking a private path away does not excuse a leak beside it.
        self.land("docs/example-term.txt")
        self.check_paths(base, "docs/example-term.txt")

    def test_a_branch_behind_a_base_that_gained_a_private_path_is_clean(self):
        self.git("checkout", "-q", "-b", "feature")
        self.git("checkout", "-q", "master")
        self.land("example-term/a.txt", b"ordinary\n")
        self.git("checkout", "-q", "feature")
        self.land("clean.txt", b"ordinary\n")
        self.assertEqual(self.check("master"), (0, "", ""))

    def test_deleting_a_non_utf8_path_is_not_refused_under_a_non_ascii_rule(self):
        self.make_ops('[private]\nterms = ["Za\u017c\u00f3\u0142\u0107"]\n')
        name = b"caf\xe9.txt"
        self.land(name, b"ordinary\n")
        base = self.rev("HEAD")
        os.unlink(os.path.join(os.fsencode(self.repo), name))
        self.land_tree()
        self.assertEqual(self.check(base), (0, "", ""))

    def test_a_change_in_place_at_a_private_path_is_clean(self):
        self.land("example-term/a.txt", b"ordinary\n")
        base = self.rev("HEAD")
        self.land("example-term/a.txt", b"more\n")
        self.git("update-index", "--chmod=+x", "example-term/a.txt")
        self.commit("ordinary work")
        self.assertEqual(self.check(base), (0, "", ""))

    def test_the_users_diff_config_hides_no_path(self):
        os.makedirs(os.path.join(self.repo, "sub"))
        self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},example-term")
        self.commit("ordinary work")
        for key, value in (("diff.relative", "true"), ("diff.ignoreSubmodules", "all")):
            self.git("config", key, value)
            with self.subTest(key=key):
                code, out, err = self.check(cwd=os.path.join(self.repo, "sub"))
                self.assertEqual((code, err), (1, ""))
                self.assertIn(f"path example-term: {self.FOUND}", out)
            self.git("config", "--unset", key)

    def test_a_non_utf8_path_a_non_ascii_rule_may_hide_is_exit_4(self):
        self.make_ops('[private]\nterms = ["Za\u017c\u00f3\u0142\u0107"]\n')
        self.land("Za\u017c\u00f3\u0142\u0107".encode("cp1250") + b"/a.txt")
        code, out, err = self.check()
        self.assertEqual((code, out), (4, ""))
        self.assertIn("cannot scan: ", err)
        self.assertEqual(len(err.splitlines()), 1)


class LocalRefTest(TermRepo):
    """No local ref hides what the branch really adds."""

    def setUp(self):
        super().setUp()
        self.git("update-ref", "refs/remotes/origin/master", self.base)
        self.git("update-ref", "refs/remotes/origin/main", self.base)
        self.git("checkout", "-q", "-b", "work")

    def check_found(self, *argv):
        code, out, err = self.run_cli("--ops", self.ops, *argv)
        self.assertEqual((code, err), (1, ""))
        self.assertIn(f"diff notes.md:1: {self.FOUND}", out)

    def test_a_tag_named_like_the_base_hides_no_commit(self):
        self.land("notes.md", b"example-term\n")
        for name in ("origin/master", "origin/main", "master"):
            self.git("tag", name, "HEAD")
        self.check_found()
        for base in ("origin/master", "origin/main", "origin/main~0", "master"):
            with self.subTest(base=base):
                self.check_found("--base", base)
                with mock.patch.dict(os.environ, {"BASE_REF": base}):
                    self.check_found()

    def test_a_tag_named_like_the_remote_hides_no_commit(self):
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.land("notes.md", b"example-term\n")
        self.git("tag", "origin", "HEAD")
        self.check_found("--base", "origin")

    def test_an_unreadable_default_base_has_a_readable_name(self):
        self.git("update-ref", "-d", "refs/remotes/origin/master")
        code, out, err = self.run_cli("--ops", self.ops)
        self.assertEqual((code, out), (4, ""))
        self.assertIn("cannot list origin/master..HEAD: ", err)

    def test_a_replace_ref_hides_no_message_line_or_path(self):
        self.land("clean.md", b"clean\n")
        clean = self.rev("HEAD")
        self.git("reset", "-q", "--hard", self.base)
        self.write("example-term.md", "example-term\n")
        self.git("add", "-A")
        self.commit("add example-term")
        self.git("replace", self.rev("HEAD"), clean)
        code, out, err = self.run_cli("--ops", self.ops)
        self.assertEqual((code, err), (1, ""))
        for where in ("commit ", "diff example-term.md:1: ", "path example-term.md: "):
            self.assertIn(f"\n{where}", f"\n{out}")

    def test_a_graft_hides_no_message_line_or_path(self):
        self.write("example-term.md", "example-term\n")
        self.git("add", "-A")
        self.commit("add example-term")
        graft(self.repo, self.base, self.rev("HEAD"))
        code, out, err = self.run_cli("--ops", self.ops)
        self.assertEqual((code, err), (1, ""))
        for where in ("commit ", "diff example-term.md:1: ", "path example-term.md: "):
            self.assertIn(f"\n{where}", f"\n{out}")


class BehindTest(TermRepo):
    """A branch is charged with what it adds, not with what its base took away."""

    def setUp(self):
        super().setUp()
        self.land("example-term/a.txt", b"ordinary\n")
        self.land("b.txt", b"one\nexample-term\n")
        self.git("checkout", "-q", "-b", "feature")
        self.land("clean.txt", b"ordinary\n")
        self.git("checkout", "-q", "master")
        self.git("rm", "-q", "example-term/a.txt")
        self.land("b.txt", b"one\n")
        self.commit_empty("remove example-term")
        self.git("checkout", "-q", "feature")

    def test_what_the_base_removed_later_is_clean(self):
        self.assertEqual(self.check("master"), (0, "", ""))

    def test_a_path_or_line_the_branch_adds_is_found_behind_and_merged(self):
        self.land("docs/example-term.txt", b"ordinary\n")
        self.land("c.txt", b"example-term\n")
        for state in ("behind", "merged"):
            with self.subTest(state=state):
                code, out, err = self.check("master")
                self.assertEqual((code, err), (1, ""))
                self.assertEqual(
                    out.splitlines()[::2],
                    [f"diff c.txt:1: {self.FOUND}", f"path docs/example-term.txt: {self.FOUND}"],
                )
            self.merge("master")

    def test_a_line_or_path_a_merge_brings_back_is_found(self):
        self.merge("master")
        self.git("checkout", "-q", "HEAD^1", "--", "b.txt", "example-term/a.txt")
        self.land_tree()
        code, out, _ = self.check("master")
        self.assertEqual(code, 1)
        self.assertIn("diff b.txt:2: ", out)
        self.assertIn("path example-term/a.txt: ", out)

    def test_with_two_merge_bases_an_added_path_and_line_are_found(self):
        old = self.rev("feature")
        self.merge("master")
        self.git("checkout", "-q", "master")
        self.merge(old, "--no-ff")
        self.git("checkout", "-q", "feature")
        self.land("example-term.txt", b"example-term\n")
        code, out, err = self.check("master")
        self.assertEqual((code, err), (1, ""))
        self.assertIn("diff example-term.txt:1: ", out)
        self.assertIn("path example-term.txt: ", out)

    def test_no_merge_base_is_exit_4(self):
        self.git("checkout", "-q", "--orphan", "fresh")
        self.land_tree()
        code, out, err = self.check("master")
        self.assertEqual((code, out), (4, ""))
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertIn("cannot diff master...HEAD: ", err)
        self.assertIn("no merge base", err)

    def merge(self, ref, *options):
        ident = ("-c", "user.name=t", "-c", "user.email=t@t")
        self.git(*ident, "merge", "-q", "--no-edit", *options, ref)


class GitFailureTest(unittest.TestCase):
    """The verb over a fake git: no real git and no repository."""

    #: Each git read in `collect`, with the words its failure starts with.
    READS = (
        ("log", "cannot list main..HEAD"),
        ("commit", "cannot read commit abc123"),
        ("branch", "cannot read the branch name"),
        ("diff", "cannot diff main...HEAD"),
        ("paths", "cannot list the paths in main...HEAD"),
    )
    RAISES = (
        (FileNotFoundError(2, "No such file or directory", "git"), "cannot run git: No such file"),
        (PermissionError(13, "Permission denied", "git"), "cannot run git: Permission denied"),
        (subprocess.TimeoutExpired(["git"], 60), "git timed out after 60 seconds"),
        (subprocess.SubprocessError("broken pipe"), "cannot run git: broken pipe"),
    )

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-leakcheck-")
        self.addCleanup(tmp.cleanup)
        self.ops = os.path.join(tmp.name, "ops")
        os.makedirs(self.ops)
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write('[private]\nterms = ["Acme Client"]\n')
        for name, value in (("_hostname", "host-1.example.com"), ("_homedir", "/users/someone")):
            seam = mock.patch.object(leakcli, name, return_value=value)
            seam.start()
            self.addCleanup(seam.stop)

    def run_cli(self, *argv, failing=None, failure=None, message="ordinary work"):
        """The verb with git faked; the `failing` read raises or returns `failure`."""
        log = record(b"abc123", message.encode())
        outputs = {"log": log, "branch": b"work\n", "diff": b"", "paths": b""}

        def answer(args):
            read = read_name(args)
            if read == failing:
                return failure
            if read == "commit":
                return stored(log, args[-1])
            return NO_REF if read == "show-ref" else outputs[read]

        out, err = io.StringIO(), io.StringIO()
        # `gitrun` is the only caller: patching here keeps its contract in the test.
        with stub_git(answer):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["leakcheck", "--ops", self.ops, "--base", "main", *argv])
        return code, out.getvalue(), err.getvalue()

    def check_refusal(self, result, *words):
        code, out, err = result
        self.assertEqual(code, 4, err)
        self.assertEqual(out, "")
        self.assertEqual(len(err.splitlines()), 1, err)
        self.assertTrue(err.startswith("korapy leakcheck: "), err)
        self.assertNotIn("Traceback", err)
        for word in words:
            self.assertIn(word, err)

    def test_a_git_that_cannot_run_is_exit_4_at_every_read(self):
        for read, doing in self.READS:
            for failure, reason in self.RAISES:
                for flags in ((), ("--json",)):
                    with self.subTest(read=read, failure=type(failure).__name__, flags=flags):
                        result = self.run_cli(*flags, failing=read, failure=failure)
                        self.check_refusal(result, doing, reason)

    def test_a_git_that_cannot_run_is_exit_4_when_it_resolves_the_base(self):
        for failure, reason in self.RAISES:
            with self.subTest(failure=type(failure).__name__):
                result = self.run_cli(failing="show-ref", failure=failure)
                self.check_refusal(result, "cannot resolve main", reason)

    def test_a_nonzero_git_is_exit_4_at_every_read(self):
        failure = (127, b"", b"git: not found")
        for read, doing in self.READS:
            for flags in ((), ("--json",)):
                with self.subTest(read=read, flags=flags):
                    result = self.run_cli(*flags, failing=read, failure=failure)
                    self.check_refusal(result, f"{doing}: git: not found")

    def test_a_silent_git_failure_still_names_a_reason(self):
        for status, reason in (
            (3, "git exited with status 3"),
            (-9, "git was killed by signal 9"),
        ):
            failure = (status, b"", b"")
            for read, doing in self.READS:
                with self.subTest(read=read, status=status):
                    result = self.run_cli(failing=read, failure=failure)
                    self.check_refusal(result, f"{doing}: {reason}\n")

    def test_a_clean_range_is_exit_0(self):
        self.assertEqual(self.run_cli(), (0, "", ""))

    def test_a_finding_is_still_exit_1(self):
        code, out, err = self.run_cli(message="land Acme Client work")
        self.assertEqual(code, 1, err)
        self.assertIn(TERM, out)

    def run_bytes(self, *argv, **reads):
        """The verb over a git whose output is bytes; `reads` replaces an answer."""
        answers = {"log": record(b"abc123", b"ordinary work"), "branch": b"work\n"}
        answers.update({"diff": b"", "paths": b"", "show-ref": NO_REF, **reads})

        def answer(args):
            read = read_name(args)
            return stored(answers["log"], args[-1]) if read == "commit" else answers[read]

        out, err = io.StringIO(), io.StringIO()
        with stub_git(answer):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["leakcheck", "--ops", self.ops, "--base", "main", *argv])
        return code, out.getvalue(), err.getvalue()

    @staticmethod
    def added(line):
        return b"diff --git a/a.txt b/a.txt\n+++ b/a.txt\n@@ -0,0 +1,1 @@\n+" + line + b"\n"

    def test_a_term_after_any_line_separator_is_found(self):
        for char in NOT_NEWLINES:
            text = f"ordinary{char}Acme Client".encode()
            for where, reads in (
                ("commit abc123", {"log": record(b"abc123", text)}),
                (
                    "commit def456",
                    {"log": record(b"abc123", b"x") + record(b"def456", b"s\n\n" + text)},
                ),
                ("diff a.txt:1", {"diff": self.added(text)}),
            ):
                with self.subTest(char=ascii(char), where=where):
                    code, out, err = self.run_bytes(**reads)
                    self.assertEqual((code, err), (1, ""))
                    self.assertIn(f"{where}: {TERM} (korapy.toml)\n  ordinary", out)

    def test_a_term_after_any_line_separator_in_the_body_is_found(self):
        path = os.path.join(self.ops, "body.md")
        for char in NOT_NEWLINES:
            with open(path, "wb") as handle:
                handle.write(f"one\r\nx{char}Acme Client\r\n".encode())
            with self.subTest(char=ascii(char)):
                code, out, err = self.run_bytes("--body", path, "--json")
                self.assertEqual((code, err), (1, ""))
                (finding,) = json.loads(out)["findings"]
                self.assertEqual((finding["where"], finding["line"]), ("body", 2))
                self.assertEqual(finding["column"], 3)

    def test_an_empty_message_does_not_shift_the_next_commit(self):
        log = b"abc123\ntree 1234\n\n\x00" + record(b"def456", b"land Acme Client")
        code, out, err = self.run_bytes(log=log)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("commit def456: Acme Client", out)

    def test_a_commit_without_its_text_is_exit_4(self):
        log = record(b"abc123", b"one") + b"def456\x00"
        self.check_refusal(self.run_bytes(log=log), "cannot list")

    def test_a_log_cut_off_inside_its_last_record_is_exit_4(self):
        for last in (b"def4", record(b"def456", b"land Acme")[:-1]):
            with self.subTest(last=last):
                log = record(b"abc123", b"one") + last
                self.check_refusal(self.run_bytes(log=log), "cannot list")

    def test_a_path_listing_that_does_not_pair_up_is_exit_4(self):
        for listing in (
            b"A\x00a.txt",
            b"A\x00",
            b"A\x00a\x00A",
            b"A\x00a\x00A\x00",
            b"\x00a\x00",
            b"A\x00\x00",
        ):
            with self.subTest(listing=listing):
                self.check_refusal(self.run_bytes(paths=listing), "cannot list the paths")

    def test_a_rule_bytes_after_a_separator_may_hide_is_exit_4(self):
        self.configure("terms", "Za\u017c\u00f3\u0142\u0107")
        raw = "Za\u017c\u00f3\u0142\u0107".encode("cp1250")
        for char in NOT_NEWLINES:
            text = b"x" + char.encode() + raw
            for reads in ({"diff": self.added(text)}, {"log": record(b"abc123", text)}):
                with self.subTest(char=ascii(char), read=list(reads)):
                    self.check_refusal(self.run_bytes(**reads), "undecodable bytes")

    def test_undecodable_bytes_without_a_term_are_clean(self):
        for read, text in (
            ("log", record(b"abc123", b"caf\xe9")),
            ("branch", b"caf\xe9\n"),
            ("diff", self.added(b"caf\xe9")),
            ("paths", b"A\x00caf\xe9\x00"),
        ):
            with self.subTest(read=read):
                self.assertEqual(self.run_bytes(**{read: text}), (0, "", ""))

    def test_a_term_beside_undecodable_bytes_is_still_found(self):
        for read, text in (
            ("log", record(b"abc123", b"caf\xe9 Acme Client")),
            ("branch", b"caf\xe9Acme Client\n"),
            ("diff", self.added(b"\xe9Acme Client\xe9")),
            ("paths", b"A\x00\xe9Acme Client\xe9\x00"),
        ):
            with self.subTest(read=read):
                code, out, err = self.run_bytes(**{read: text})
                self.assertEqual((code, err), (1, ""))
                self.assertIn(TERM, out)

    #: Private rules a legacy encoding can hide: the key, the text, the codec.
    HIDDEN = (
        ("terms", "Za\u017c\u00f3\u0142\u0107", "Za\u017c\u00f3\u0142\u0107", "cp1250"),
        ("terms", "Za\u017c\u00f3\u0142\u0107", "Za\u017c\u00f3\u0142\u0107", "iso8859_2"),
        ("terms", "\u9867\u5ba2", "\u9867\u5ba2", "euc_jp"),
        ("patterns", "caf\u00e9-[0-9]+", "caf\u00e9-42", "latin-1"),
        ("patterns", "m\\u00fcller", "m\u00fcller", "latin-1"),
        ("patterns", "m\\xfcller", "m\u00fcller", "latin-1"),
        ("patterns", "m\\374ller", "m\u00fcller", "latin-1"),
        (
            "patterns",
            "m\\N{LATIN SMALL LETTER U WITH DIAERESIS}ller",
            "m\u00fcller",
            "latin-1",
        ),
    )

    def configure(self, key, text):
        with open(os.path.join(self.ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(f"[private]\n{key} = ['{text}']\n")

    def test_a_rule_undecodable_bytes_may_hide_is_exit_4(self):
        for key, rule, text, codec in self.HIDDEN:
            self.configure(key, rule)
            raw = text.encode(codec)
            for reads in (
                {"diff": self.added(raw)},
                {"log": record(b"abc123", raw)},
                {"branch": raw + b"\n"},
                {"paths": b"A\x00dir/" + raw + b"\x00"},
                {"paths": b"A\x00" + raw + b"/a.txt\x00"},
            ):
                for flags in ((), ("--json",)):
                    with self.subTest(rule=rule, codec=codec, read=list(reads), flags=flags):
                        result = self.run_bytes(*flags, **reads)
                        self.check_refusal(result, "cannot scan: undecodable bytes or NULs")
                        self.assertNotIn(rule, result[2])
                        self.assertNotIn("a.txt", result[2])

    def test_undecodable_bytes_outside_the_added_lines_are_not_refused(self):
        self.configure("terms", "\u9867\u5ba2")
        diff = (
            b"diff --git a/a.txt b/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n"
            b" caf\xe9\n-caf\xe9\n+clean\n"
        )
        self.assertEqual(self.run_bytes(diff=diff), (0, "", ""))

    def test_a_backslash_in_a_plain_term_is_not_an_escape(self):
        self.configure("terms", "share\\users")
        self.assertEqual(self.run_bytes(diff=self.added(b"caf\xe9")), (0, "", ""))

    def test_a_finding_wins_over_the_refusal(self):
        self.configure("terms", "Caf\u00e9 Client")
        code, out, err = self.run_bytes(diff=self.added(b"caf\xe9 client \xf3\xb3"))
        self.assertEqual((code, err), (1, ""))
        self.assertIn("diff a.txt:1", out)

    def test_a_deleted_working_directory_is_exit_4(self):
        gone = FileNotFoundError(2, "No such file or directory")
        for flags in ((), ("--json",)):
            with self.subTest(flags=flags):
                with mock.patch.object(os, "getcwd", side_effect=gone):
                    self.check_refusal(self.run_cli(*flags), "working directory", "No such file")


class GuardTermsTest(RepoCase):
    def test_guard_terms_match_the_from_table_form(self):
        ops = self.make_ops('[private]\nterms = ["Acme Client"]\npatterns = ["acme-[0-9]+"]\n')
        table = settings.read_project(ops)
        project_name = os.path.join(ops, "korapy.toml")
        self.assertEqual(
            leakcli.guard_terms(ops),
            leakcli.guard_terms_from_table(table, ops, project_name=project_name),
        )

    def test_guard_terms_without_a_root_match_the_empty_table_form(self):
        self.assertEqual(
            leakcli.guard_terms(None),
            leakcli.guard_terms_from_table({}, None, project_name=settings.PROJECT_FILE),
        )

    def test_project_name_is_required(self):
        with self.assertRaises(TypeError):
            leakcli.guard_terms_from_table({}, None)  # ty: ignore[missing-argument]


if __name__ == "__main__":
    unittest.main()
