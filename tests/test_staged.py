"""The pre-commit scan: format-file selection and staged-line rules."""

import random
import re
import time
import unittest

from korapy import staged
from tests.test_gitrun import NOT_NEWLINES


class PythonFiles(unittest.TestCase):
    def test_python_files_pass_and_others_drop(self):
        self.assertEqual(
            staged.python_files(["src/korapy/push.py", "docs/guide.md", "Makefile", None, ""]),
            ["src/korapy/push.py"],
        )

    def test_no_staged_names_is_no_work(self):
        self.assertEqual(staged.python_files([]), [])
        self.assertEqual(staged.python_files(None), [])


class ScanLine(unittest.TestCase):
    def test_clean_line_has_no_hits(self):
        self.assertEqual(staged.scan_line("from korapy import push"), [])

    def test_em_dash_hits(self):
        hits = staged.scan_line("value " + "\u2014" + " end")
        self.assertEqual([rule for rule, _ in hits], [staged.RULE_EM_DASH])

    def test_conflict_chevrons_hit(self):
        self.assertEqual(
            [rule for rule, _ in staged.scan_line("<<<<<<< HEAD")], [staged.RULE_CONFLICT]
        )
        self.assertEqual(
            [rule for rule, _ in staged.scan_line(">>>>>>> other")], [staged.RULE_CONFLICT]
        )

    def test_conflict_divider_hits(self):
        self.assertEqual([rule for rule, _ in staged.scan_line("=======")], [staged.RULE_CONFLICT])

    def test_sevens_inside_code_do_not_hit(self):
        self.assertEqual(staged.scan_line("x = a == b"), [])
        self.assertEqual(staged.scan_line("x = 1 << 7"), [])

    def test_foreign_email_hits(self):
        hits = staged.scan_line("contact jane@" + "example.netx for access")
        self.assertEqual([rule for rule, _ in hits], [staged.RULE_PERSONAL])

    def test_example_and_project_domains_pass(self):
        for text in (
            "contact jane@example.com for access",
            "mail suite@korapy.invalid about it",
            "see sub.example.org for details",
        ):
            self.assertEqual(staged.scan_line(text), [], text)

    def test_service_ssh_identity_passes(self):
        # Built by substitution, like the hits below: no source line
        # carries a scannable address either way.
        line = "Accepts `git@" + "github.com:owner/name`"
        self.assertEqual(staged.scan_line(line), [])

    def test_other_identities_at_the_service_domain_hit(self):
        hits = staged.scan_line("contact jane@" + "github.com for access")
        self.assertEqual([rule for rule, _ in hits], [staged.RULE_PERSONAL])

    def test_foreign_ip_hits(self):
        hits = staged.scan_line("the host is 10.20.30." + "40 today")
        self.assertEqual([rule for rule, _ in hits], [staged.RULE_PERSONAL])

    def test_documentation_ranges_pass(self):
        for text in (
            "bind 127.0.0.1 by default",
            "use 192.0.2.10 as the example peer",
            "use 198.51.100.7 as the example peer",
            "use 203.0.113.9 as the example peer",
        ):
            self.assertEqual(staged.scan_line(text), [], text)

    def test_short_version_numbers_pass(self):
        self.assertEqual(staged.scan_line("needs runtime 18.14 or newer"), [])

    def test_dotted_quad_versions_flag(self):
        hits = staged.scan_line("needs runtime 18.14.0." + "1 or newer")
        self.assertEqual([rule for rule, _ in hits], [staged.RULE_PERSONAL])

    def test_home_paths_hit(self):
        # Split across literals: no source line carries a scannable hit.
        home = "read " + "/" + "home/jane/state.json"
        other = "read " + "/" + "Users/jane/state.json"
        self.assertEqual([rule for rule, _ in staged.scan_line(home)], [staged.RULE_PERSONAL])
        self.assertEqual([rule for rule, _ in staged.scan_line(other)], [staged.RULE_PERSONAL])

    def test_tilde_paths_pass(self):
        self.assertEqual(staged.scan_line("read ~/.config/korapy/state.json"), [])


#: Fixture diffs build their personal-data hits by substitution, so no
#: added test line carries a hit the pre-commit gate would refuse.
HIT = "jane@" + "private.example"

#: Bare ignores are built the same way: an added test line carrying a
#: bare ignore would fail the very gate it tests.
BARE_CODE = "# no" + "qa: TID251"
BARE_BLANKET = "# no" + "qa"
JUSTIFIED = "# noqa: TID251 - the seam owns this call"


class NoqaLine(unittest.TestCase):
    def check(self, path, text):
        return [finding.rule for finding in staged.scan_lines([(path, 1, text)])]

    def test_a_justified_ignore_has_no_hits(self):
        self.assertEqual(self.check("x.py", "import x " + JUSTIFIED), [])

    def test_a_plain_comment_has_no_hits(self):
        self.assertEqual(self.check("x.py", "import x  # the seam owns it"), [])
        self.assertEqual(self.check("x.py", "a bare ignore fails the gate"), [])

    def test_a_code_without_a_reason_hits(self):
        self.assertEqual(self.check("x.py", "import x  " + BARE_CODE), [staged.RULE_NOQA])

    def test_a_blanket_ignore_hits(self):
        self.assertEqual(self.check("x.py", "import x  " + BARE_BLANKET), [staged.RULE_NOQA])

    def test_a_dash_without_text_hits(self):
        self.assertEqual(self.check("x.py", "import x  " + BARE_CODE + " -"), [staged.RULE_NOQA])

    def test_a_reason_with_codes_hits_nothing(self):
        line = "import x  # noqa: TID251, F401 - the seam owns both"
        self.assertEqual(self.check("x.py", line), [])

    def test_prose_outside_python_never_hits(self):
        self.assertEqual(self.check("notes.md", "word " + BARE_CODE), [])


class ScanDiff(unittest.TestCase):
    DIFF = """diff --git a/src/korapy/push.py b/src/korapy/push.py
index 111..222 100644
--- a/src/korapy/push.py
+++ b/src/korapy/push.py
@@ -1,0 +1,2 @@
+contact USER_AT_HOST for access
+clean line
""".replace("USER_AT_HOST", HIT)

    def test_added_lines_scanned_with_path_and_number(self):
        found = staged.scan_diff(self.DIFF)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].path, "src/korapy/push.py")
        self.assertEqual(found[0].line, 1)
        self.assertEqual(found[0].rule, staged.RULE_PERSONAL)

    def test_an_added_line_is_scanned_to_its_newline(self):
        for char in NOT_NEWLINES:
            for text, rule in (
                (HIT, staged.RULE_PERSONAL),
                ("\u2014", staged.RULE_EM_DASH),
            ):
                diff = f"+++ b/f\n@@ -0,0 +1,2 @@\n+x{char}y\n+x{char}{text}\n"
                with self.subTest(char=ascii(char), rule=rule):
                    (found,) = staged.scan_diff(diff)
                    self.assertEqual((found.path, found.line, found.rule), ("f", 2, rule))

    def test_added_text_that_starts_with_plus_plus_is_scanned(self):
        head = "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -0,0 +4,2 @@\n"
        (found,) = staged.scan_diff(f"{head}+++ x \u2014\n+clean\n")
        self.assertEqual((found.path, found.line, found.rule), ("f", 4, staged.RULE_EM_DASH))
        (found,) = staged.scan_diff(f"{head}+++ x\n+{HIT}\n")
        self.assertEqual((found.path, found.line, found.rule), ("f", 5, staged.RULE_PERSONAL))

    def test_a_quoted_name_is_reported_as_it_is(self):
        diff = f'+++ "b/caf\\303\\251.py"\n@@ -0,0 +1 @@\n+x  {BARE_CODE}\n'
        (found,) = staged.scan_diff(diff)
        self.assertEqual((found.path, found.rule), ("caf\u00e9.py", staged.RULE_NOQA))

    def test_a_crlf_conflict_divider_hits(self):
        (found,) = staged.scan_diff("+++ b/f\n@@ -0,0 +1 @@\n+=======\r\n")
        self.assertEqual(found.rule, staged.RULE_CONFLICT)

    def test_removed_and_context_lines_ignored(self):
        diff = "--- a/f\n+++ b/f\n@@ -5,2 +5,1 @@\n-old " + HIT + " here\n same\n"
        self.assertEqual(staged.scan_diff(diff), [])

    def test_deleted_file_has_no_added_lines(self):
        diff = """--- a/f
+++ /dev/null
@@ -1 +0,0 @@
-gone
"""
        self.assertEqual(staged.scan_diff(diff), [])

    def test_empty_diff_is_clean(self):
        self.assertEqual(staged.scan_diff(""), [])

    def test_binary_files_are_not_parsed(self):
        diff = (
            "diff --git a/img.png b/img.png\n"
            "index 111..222 100644\n"
            "Binary files a/img.png and b/img.png differ\n"
        )
        self.assertEqual(staged.scan_diff(diff), [])

    @staticmethod
    def blob(*lines, start="\0\ufffd"):
        added = "".join(f"+{line}\n" for line in (start, *lines))
        return f"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1,{len(lines) + 1} @@\n{added}"

    def test_a_binary_file_is_scanned_for_personal_data_only(self):
        noise = ("\u2014", "<" * 7 + " x", "=" * 7, "|" * 7 + " x")
        self.assertEqual(staged.scan_diff(self.blob(*noise)), [])
        for text in (HIT, "x\0/" + "home/someone/x", "8.8." + "8.8"):
            with self.subTest(text=text):
                (found,) = staged.scan_diff(self.blob(f"\ufffd\0 {text}\0", *noise))
                self.assertEqual((found.line, found.rule), (2, staged.RULE_PERSONAL))

    def test_a_text_file_with_a_stray_nul_keeps_every_rule(self):
        (found,) = staged.scan_diff(self.blob("\u2014", start="\0"))
        self.assertEqual((found.line, found.rule), (2, staged.RULE_EM_DASH))

    def test_personal_data_in_utf16_text_is_found(self):
        for start in ("\0\ufffd", "\0"):
            with self.subTest(start=start):
                (found,) = staged.scan_diff(self.blob("\0".join(HIT) + "\0", start=start))
                self.assertEqual((found.line, found.rule), (2, staged.RULE_PERSONAL))

    def test_noise_in_a_binary_file_is_not_an_email_address(self):
        for noise in (
            "qqq@" + "\u0416\u0416.xx",
            "qqq@" + "xy.z",
            "qqq@" + "x.yy",
            "qqq@" + "xy.zZ",
            "qqq@" + "xy.zz9",
            "\u0416\u0416\u0416@" + "xy.zz",
            "qq@" + "xy.zz",
            # Seen in a sound font file.
            "H@" + "5hE.JH",
        ):
            with self.subTest(noise=noise):
                self.assertEqual(staged.scan_diff(self.blob(noise)), [])
                self.assertEqual(len(staged.scan_line(noise)), 1)

    def test_an_address_in_a_binary_file_is_found(self):
        for address in (HIT, HIT.upper(), "me.too+x@" + "a.private.io"):
            for text in (address, f"\ufffd{address}\0", f"<{address}>.", f"see {address}, x"):
                with self.subTest(text=text):
                    (found,) = staged.scan_diff(self.blob(text))
                    self.assertEqual(found.excerpt, f"email address {address!r}")

    def test_a_longer_dotted_number_in_a_binary_file_is_no_address(self):
        quad = "10.20." + "30.40"
        for text in (
            f"0.{quad}",
            f"{quad}.5",
            "1.3.6." + "1.4.1." + "311",
            f".{quad}",
            f"v{quad}",
            f"{quad}a",
        ):
            with self.subTest(text=text):
                self.assertEqual(staged.scan_diff(self.blob(f"\ufffd{text}\0")), [])
        for text in (
            quad,
            f"\ufffd{quad}\0",
            f"see {quad}.",
            f"({quad}:80)",
            f"{quad}.x",
            f"0.{quad} {quad}",
        ):
            with self.subTest(text=text):
                (found,) = staged.scan_diff(self.blob(text))
                self.assertEqual(found.excerpt, f"IP address {quad!r}")

    def test_a_text_file_keeps_the_loose_address_rule(self):
        quad = "10.20." + "30.40"
        for text in (quad, f"0.{quad}", f"{quad}.5", f".{quad}", f"{quad}.x"):
            with self.subTest(text=text):
                self.assertEqual(len(staged.scan_line(text)), 1)

    def test_a_long_run_is_scanned_in_linear_time(self):
        # A quadratic search takes seconds on each of these; a linear one, milliseconds.
        run = "U" * 40_000
        joined = "ab\0" * 14_000
        for name, text in {
            "a run": run,
            "a run before an at sign": f"{run} @",
            "a run after an at sign": f"@{run}",
            "a run between dots": f"@{'ab.' * 14_000}",
            "strings a NUL ends": f"{joined}@",
            "digits": "1" * 40_000 + " @",
            "dotted digits": "1." * 20_000 + " @",
            "spaces": "#" + " " * 40_000 + "noqa:" + " " * 40_000 + "@",
            "slashes": "/home" * 8_000 + " @",
        }.items():
            for scan in (staged.scan_line, staged.bare_noqa, self.scan_binary):
                with self.subTest(name=name, scan=scan.__name__):
                    start = time.process_time()
                    scan(text)
                    self.assertLess(time.process_time() - start, 1)

    @staticmethod
    def scan_binary(text):
        return staged.scan_binary([("f", 1, text)])

    def test_the_fast_search_finds_what_a_plain_one_finds(self):
        plain = {
            staged.EMAIL: r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+",
            staged.BINARY_EMAIL: (
                r"[A-Za-z0-9_.+-]{3,}@(?:[A-Za-z0-9-]+\.)*[A-Za-z0-9-]{2,}"
                r"\.(?:[a-z]{2,}|[A-Z]{2,})(?![A-Za-z0-9])"
            ),
        }
        rng = random.Random(2479)
        hits = 0
        for _ in range(30_000):
            text = "".join(rng.choices("abAB1@@..+-_ \u00e9\0", k=rng.randrange(6, 40)))
            for search, pattern in plain.items():
                expected = re.findall(pattern, text)
                hits += len(expected)
                self.assertEqual(list(search.find(text)), expected, ascii(text))
        self.assertGreater(hits, 1000)

    def test_an_address_right_after_an_allowed_one_is_found(self):
        text = "x@" + "example.com+" + HIT
        self.assertEqual(len(staged.personal_hits(text)), 1)

    def test_text_without_added_lines_is_clean(self):
        self.assertEqual(staged.scan_diff("not a diff at all\n"), [])

    def test_pure_rename_has_no_added_lines(self):
        diff = (
            "diff --git a/old.py b/new.py\n"
            "similarity index 100%\n"
            "rename from old.py\n"
            "rename to new.py\n"
        )
        self.assertEqual(staged.scan_diff(diff), [])

    def test_mode_only_change_has_no_added_lines(self):
        diff = "diff --git a/f.sh b/f.sh\nold mode 100644\nnew mode 100755\n"
        self.assertEqual(staged.scan_diff(diff), [])

    def test_added_line_without_a_file_header_fails_closed(self):
        found = staged.scan_diff("@@ -1 +1 @@\n+orphan added line\n")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].rule, staged.RULE_CONFLICT)

    def test_bare_noqa_in_python_is_flagged_with_path(self):
        diff = "--- a/x.py\n+++ b/x.py\n@@ -1 +1,2 @@\n keep\n+import x  " + BARE_CODE + "\n"
        found = staged.scan_diff(diff)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].path, "x.py")
        self.assertEqual(found[0].rule, staged.RULE_NOQA)

    def test_bare_noqa_outside_python_is_ignored(self):
        diff = "--- a/notes.md\n+++ b/notes.md\n@@ -1 +1,2 @@\n keep\n+word " + BARE_CODE + "\n"
        self.assertEqual(staged.scan_diff(diff), [])


class ScanPaths(unittest.TestCase):
    def test_personal_data_in_a_path_is_found(self):
        cases = {
            "docs/jane@" + "private.example": "email address",
            "hosts/10.20.30." + "40/notes.md": "IP address",
            "backup/ho" + "me/jane/notes.md": "home path",
            "ho" + "me/jane/notes.md": "home path",
            "Use" + "rs/jane/notes.md": "home path",
        }
        for path, reason in cases.items():
            with self.subTest(path=path):
                (found,) = staged.scan_paths(["clean.md", path])
                self.assertEqual((found.path, found.line), (path, None))
                self.assertEqual(found.rule, staged.RULE_PERSONAL)
                self.assertIn(reason, found.excerpt)

    def test_the_allowed_values_and_the_line_rules_do_not_hit(self):
        names = (
            "suite@korapy.invalid",
            "127.0.0.1/a",
            "one \u2014 two",
            "=" * 7,
            "units/a@.service",
        )
        self.assertEqual(staged.scan_paths(names), [])

    def test_an_odd_path_stays_on_one_report_line(self):
        found = staged.scan_paths(["one\ntwo\t/jane@" + "private.example"])
        (line,) = staged.format_report(found)
        self.assertTrue(
            line.startswith("pre-commit: path one two /jane@" + "private.example: personal-data: "),
            line,
        )
        self.assertTrue(line.isprintable())


class FormatReport(unittest.TestCase):
    def test_clean_scan_reports_nothing(self):
        self.assertEqual(staged.format_report([]), [])

    def test_each_finding_is_one_line(self):
        lines = staged.format_report([staged.Finding("f.py", 3, staged.RULE_EM_DASH, "em-dash")])
        self.assertEqual(len(lines), 1)
        self.assertIn("f.py:3", lines[0])
        self.assertIn(staged.RULE_EM_DASH, lines[0])


class FormatArgv(unittest.TestCase):
    def test_format_check_targets_staged_files(self):
        self.assertEqual(staged.FORMAT_ARGV[:2], ("uv", "format"))
        self.assertIn("--check", staged.FORMAT_ARGV)

    def test_format_argv_matches_the_hook(self):
        from pathlib import Path

        hook = (Path(__file__).resolve().parent.parent / ".githooks" / "pre-commit").read_text()
        start = hook.index("uv format")
        words = hook[start:].split()
        self.assertEqual(tuple(words[: len(staged.FORMAT_ARGV)]), staged.FORMAT_ARGV)

    def test_format_argv_matches_makefile_lint(self):
        from pathlib import Path

        lines = (Path(__file__).resolve().parent.parent / "Makefile").read_text().splitlines()
        lint = [line for line in lines if line.strip().startswith("uv format --check")]
        self.assertEqual(len(lint), 1)
        # The Makefile formats the whole tree, so it carries no `--`
        # separator; every other word must match the hook's check.
        self.assertEqual(tuple(lint[0].split()), tuple(w for w in staged.FORMAT_ARGV if w != "--"))

    def test_ruff_argv_runs_the_locked_check(self):
        self.assertEqual(staged.RUFF_ARGV[:4], ("uv", "run", "--locked", "ruff"))
        self.assertIn("check", staged.RUFF_ARGV)

    def test_ruff_argv_matches_the_hook(self):
        from pathlib import Path

        hook = (Path(__file__).resolve().parent.parent / ".githooks" / "pre-commit").read_text()
        start = hook.index("uv run --locked ruff check")
        words = hook[start:].split()
        self.assertEqual(tuple(words[: len(staged.RUFF_ARGV)]), staged.RUFF_ARGV)

    def test_ruff_argv_matches_makefile_lint(self):
        from pathlib import Path

        lines = (Path(__file__).resolve().parent.parent / "Makefile").read_text().splitlines()
        lint = [line for line in lines if line.strip().startswith("uv run --locked ruff check")]
        self.assertEqual(len(lint), 1)
        # The Makefile lints the whole tree, so it carries no `--`
        # separator; every other word must match the hook's check.
        self.assertEqual(tuple(lint[0].split()), tuple(w for w in staged.RUFF_ARGV if w != "--"))


if __name__ == "__main__":
    unittest.main()
