"""The leak guard: private terms never cross from the ops side to the shared side."""

import os
import random
import tempfile
import unicodedata
import unittest
import unittest.mock

from korapy import gitrun, leakguard, settings
from tests.test_gitrun import NOT_NEWLINES, SEPARATORS

TERM = leakguard.Term("term", "Acme Client", "korapy.toml")
PATTERN = leakguard.Term("pattern", "acme-[0-9]+", "korapy.toml")


def terms(*items):
    return list(items)


class ScanTest(unittest.TestCase):
    def test_a_plain_term_matches_case_insensitively(self):
        (match,) = leakguard.scan("shipping ACME CLIENT work", terms(TERM))
        self.assertEqual((match.line, match.column), (1, 10))
        self.assertEqual(match.term, TERM)
        self.assertEqual(match.excerpt, "shipping ACME CLIENT work")

    def test_a_pattern_matches_case_insensitively(self):
        (match,) = leakguard.scan("see ACME-42 here", terms(PATTERN))
        self.assertEqual((match.line, match.column), (1, 5))

    def test_a_non_ascii_term_matches_its_undecodable_spelling(self):
        term = leakguard.Term("term", "Caf\u00e9 Client", "korapy.toml")
        for line in ("the caf\u00e9 client", "the CAF\ufffd Client"):
            with self.subTest(line=line):
                (match,) = leakguard.scan(line, terms(term))
                self.assertEqual((match.line, match.column), (1, 5))
        for line in ("the cafe client", "the caf\ufffd", "\ufffd"):
            with self.subTest(line=line):
                self.assertEqual(leakguard.scan(line, terms(term)), [])

    def test_a_non_ascii_rule_matches_either_unicode_form(self):
        # Two marks: the middle spelling is neither NFC nor NFD.
        viet = "Ti\u1ebfn", ("ti\u1ebfn", "ti\u00ea\u0301n", "tie\u0302\u0301n")
        for name, spellings in (
            ("Caf\u00e9 Client", ("caf\u00e9 client", "CAFE\u0301 Client")),
            ("\ud55c\uae00", ("\ud55c\uae00", unicodedata.normalize("NFD", "\ud55c\uae00"))),
            viet,
        ):
            for form in ("NFC", "NFD"):
                text = unicodedata.normalize(form, name)
                for kind in ("term", "pattern"):
                    rule = terms(leakguard.Term(kind, text, "korapy.toml"))
                    for line in spellings:
                        with self.subTest(kind=kind, rule=ascii(text), line=ascii(line)):
                            (match,) = leakguard.scan(f"xy {line}", rule)
                            self.assertEqual((match.line, match.column), (1, 4))
                            (hit,) = leakguard.check_paths([f"d/{line}/a"], rule)
                            self.assertEqual(hit.column, 3)

    def test_an_escaped_letter_in_a_pattern_matches_either_form(self):
        for text in (r"m\u00fcller", r"m\xfcller", r"mu\u0308ller"):
            for line in ("M\u00fcller", "mu\u0308ller"):
                with self.subTest(rule=text, line=ascii(line)):
                    rule = terms(leakguard.Term("pattern", text, "korapy.toml"))
                    self.assertEqual(len(leakguard.scan(line, rule)), 1)

    def test_a_pattern_does_not_hit_the_letter_it_excludes(self):
        composed = (
            ("Andr[^\u00e9]", "Andr\u00e9"),
            ("caf(?!\u00e9)", "a caf\u00e9"),
            (r"caf(?!\u00e9)", "a caf\u00e9"),
            (r"caf(?!\xe9)", "a caf\u00e9"),
            (r"caf(?!\351)", "a caf\u00e9"),
            (r"caf(?!\xe9)|\u00fcbe|\U000000fc", "a caf\u00e9"),
            (r"caf(?!\N{LATIN SMALL LETTER E WITH ACUTE})", "a caf\u00e9"),
            (r"caf[^\u00e9]|\\u0301", "a caf\u00e9"),
            ("caf[^\u00e9]|\u9867", "a caf\u00e9"),
        )
        for text, line in (
            *composed,
            ("cafe(?!\u0301)", "a caf\u00e9"),
            ("cafe(?!\u0301)", "a cafe\u0301"),
            (r"cafe(?!\u0301)", "a caf\u00e9"),
        ):
            rule = terms(leakguard.Term("pattern", text, "korapy.toml"))
            with self.subTest(rule=ascii(text), line=ascii(line)):
                self.assertEqual(leakguard.scan(line, rule), [])
                self.assertEqual(len(leakguard.scan("Andrew cafes \\u0301", rule)), 1)

    def test_a_pattern_with_a_mark_apart_from_its_letter_matches_either_form(self):
        for text in (
            "caf(?:e)\u0301",
            r"cafe[\u0300-\u036f]",
            "cafe[\u0301]|\u00fc",
            r"cafe\N{COMBINING ACUTE ACCENT}",
            r"caf\351|e\u0301y",
        ):
            rule = terms(leakguard.Term("pattern", text, "korapy.toml"))
            for line in ("caf\u00e9", "cafe\u0301"):
                with self.subTest(rule=ascii(text), line=ascii(line)):
                    self.assertEqual(len(leakguard.scan(line, rule)), 1)

    def test_an_ascii_rule_hits_only_what_is_written(self):
        for kind, text in (("term", "cafe"), ("pattern", "cafe"), ("pattern", "caf[a-z]")):
            rule = terms(leakguard.Term(kind, text, "korapy.toml"))
            with self.subTest(kind=kind, rule=text):
                self.assertEqual(len(leakguard.scan("a Cafe\u0301", rule)), 1)
                self.assertEqual(leakguard.scan("a Caf\u00e9", rule), [])
        exact = terms(leakguard.Term("pattern", "caf.$", "korapy.toml"))
        self.assertEqual(leakguard.scan("cafe\u0301", exact), [])

    def test_another_letter_on_the_same_base_is_no_hit(self):
        rule = terms(leakguard.Term("term", "K\u00e2", "korapy.toml"))
        for line in ("k\u1ea5", "ka\u0301", "ka"):
            with self.subTest(line=ascii(line)):
                self.assertEqual(leakguard.scan(line, rule), [])

    def test_a_non_ascii_term_is_matched_literally(self):
        term = leakguard.Term("term", "Caf\u00e9 A.B+ (C)", "korapy.toml")
        self.assertEqual(len(leakguard.scan("caf\ufffd a.b+ (c)", terms(term))), 1)
        self.assertEqual(leakguard.scan("caf\ufffd axbb c", terms(term)), [])

    def test_clean_text_matches_nothing(self):
        self.assertEqual(leakguard.scan("ordinary work", terms(TERM, PATTERN)), [])

    def test_each_line_reports_its_own_number(self):
        found = leakguard.scan("clean\nAcme Client lands\nclean", terms(TERM))
        self.assertEqual([(m.line, m.column) for m in found], [(2, 1)])

    def test_a_long_line_is_trimmed_to_80_characters(self):
        line = "x" * 90 + " Acme Client"
        (match,) = leakguard.scan(line, terms(TERM))
        self.assertEqual(len(match.excerpt), 80)

    def test_columns_are_one_based(self):
        (match,) = leakguard.scan("ab Acme Client", terms(TERM))
        self.assertEqual(match.column, 4)

    def test_only_a_newline_ends_a_line(self):
        for char in NOT_NEWLINES:
            with self.subTest(char=ascii(char)):
                (match,) = leakguard.scan(f"x{char}y\nz{char}Acme Client", terms(TERM))
                self.assertEqual((match.line, match.column), (2, 3))

    def test_the_excerpt_stays_on_one_line(self):
        for char in SEPARATORS:
            with self.subTest(char=ascii(char)):
                (match,) = leakguard.scan(f"x{char}Acme Client", terms(TERM))
                self.assertEqual(match.excerpt, "x Acme Client")


class TermsTest(unittest.TestCase):
    def test_configured_terms_come_first_with_their_source(self):
        with tempfile.TemporaryDirectory(prefix="korapy-leak-") as ops:
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[private]\nterms = ["Acme Client"]\npatterns = ["acme-[0-9]+"]\n')
            found = leakguard.terms(
                ops, host="host-1.example.com", home="/users/someone", ops_name="ops-root"
            )
        kinds = [(term.kind, term.text, term.source) for term in found]
        self.assertIn(("term", "Acme Client", "korapy.toml"), kinds)
        self.assertIn(("pattern", "acme-[0-9]+", "korapy.toml"), kinds)

    def test_builtins_cover_the_ops_name_root_host_and_home(self):
        with tempfile.TemporaryDirectory(prefix="korapy-leak-") as ops:
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write("")
            found = leakguard.terms(
                ops,
                host="host-1.example.com",
                home="/users/someone",
                ops_name=os.path.basename(ops),
            )
        by_source = {term.source for term in found}
        self.assertIn("ops directory name", by_source)
        self.assertIn("ops root path", by_source)
        self.assertIn("host name", by_source)
        self.assertIn("home directory", by_source)

    def test_a_builtin_shorter_than_4_characters_is_ignored(self):
        found = leakguard.terms(None, host="ab", home="/x", ops_name="")
        self.assertEqual(found, [])

    def test_without_an_ops_root_only_host_and_home_apply(self):
        found = leakguard.terms(None, host="host-1.example.com", home="/users/someone", ops_name="")
        self.assertEqual(
            [(term.text, term.source) for term in found],
            [
                ("host-1.example.com", "host name"),
                ("/users/someone", "home directory"),
            ],
        )

    def test_a_bad_pattern_is_a_configuration_error_naming_the_pattern(self):
        with tempfile.TemporaryDirectory(prefix="korapy-leak-") as ops:
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[private]\npatterns = ["acme-([0-9]+"]\n')
            with self.assertRaisesRegex(settings.SettingsError, r"acme-\(\[0-9\]\+"):
                leakguard.terms(ops, host="host-1", home="/users/someone", ops_name="ops")


class TargetsTest(unittest.TestCase):
    def test_messages_report_the_short_sha(self):
        commits = [("abcdef1234567890", "land Acme Client work"), ("12345678", "clean")]
        (finding,) = leakguard.check_messages(commits, terms(TERM))
        self.assertEqual(finding.where, "commit abcdef12")
        self.assertEqual(finding.term, TERM)

    def test_a_stored_message_adds_only_what_the_message_does_not_show(self):
        cafe = leakguard.Term("term", "Caf\u00e9", "korapy.toml")
        messages = [("abc123", "Acme Client\nx\nAcme Client")]
        stored = [("abc123", "Acme Client\nacme client caf\ufffd\nAcme Client")]
        found = leakguard.check_messages(messages, terms(TERM, cafe), stored)
        self.assertEqual([(f.term, f.line) for f in found], [(TERM, 1), (TERM, 3), (TERM, 2)])

    def test_branch_body_and_diff_each_report_their_where(self):
        dashed = leakguard.Term("term", "acme-client", "korapy.toml")
        (branch,) = leakguard.check_branch("feat/acme-client-x", terms(dashed))
        self.assertEqual(branch.where, "branch")
        (body,) = leakguard.check_body("ships Acme Client", terms(TERM))
        self.assertEqual(body.where, "body")
        diff = (
            "diff --git a/src/a.py b/src/a.py\n"
            "--- a/src/a.py\n"
            "+++ b/src/a.py\n"
            "@@ -1,2 +1,3 @@\n"
            " context\n"
            "-removed\n"
            "+added Acme Client here\n"
        )
        (hit,) = leakguard.check_diff(diff, terms(TERM))
        self.assertEqual(hit.where, "diff src/a.py:2")

    def test_added_lines_without_a_path_header_still_flag(self):
        diff = "@@ -0,0 +1,2 @@\n+fine\n+Acme Client plans\n"
        found = leakguard.check_diff(diff, [leakguard.Term("term", "Acme Client", "korapy.toml")])
        self.assertEqual([f.where for f in found], ["diff unknown:2"])

    def test_the_diff_ignores_context_removed_and_header_lines(self):
        diff = (
            "diff --git a/acme-client.py b/acme-client.py\n"
            "--- a/acme-client.py\n"
            "+++ b/acme-client.py\n"
            "@@ -1,2 +1,2 @@\n"
            " acme-client context\n"
            "-acme-client removed\n"
            "+clean replacement\n"
        )
        self.assertEqual(leakguard.check_diff(diff, terms(TERM)), [])

    def test_the_diff_counts_new_file_lines_across_hunks(self):
        diff = (
            "diff --git a/a.txt b/a.txt\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1,1 +1,1 @@\n"
            "-old\n"
            "+new\n"
            "@@ -20,1 +10,1 @@\n"
            "-old\n"
            "+Acme Client lands\n"
        )
        (hit,) = leakguard.check_diff(diff, terms(TERM))
        self.assertEqual(hit.where, "diff a.txt:10")
        self.assertEqual(hit.line, 10)

    def test_added_content_starting_with_plus_plus_still_scans(self):
        diff = (
            "diff --git a/a.txt b/a.txt\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1,1 +1,2 @@\n"
            " old\n"
            "+++Acme Client leaked\n"
        )
        (hit,) = leakguard.check_diff(diff, terms(TERM))
        self.assertEqual(hit.where, "diff a.txt:2")
        self.assertEqual(hit.column, 3)

    def test_an_added_line_is_scanned_to_its_newline(self):
        for char in NOT_NEWLINES:
            diff = (
                "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
                f"@@ -1,2 +1,5 @@\n+x{char}Acme Client\n+fine\n con{char}text\n-re{char}moved\n"
                f"+x{char}y{char}Acme Client\n"
            )
            with self.subTest(char=ascii(char)):
                found = leakguard.check_diff(diff, terms(TERM))
                self.assertEqual(
                    [(f.where, f.column) for f in found], [("diff a.txt:1", 3), ("diff a.txt:4", 5)]
                )

    def test_a_separator_never_forges_a_header(self):
        for char in NOT_NEWLINES:
            diff = (
                "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -0,0 +1,2 @@\n"
                f"+x{char}diff --git a/b b/b\n+Acme Client\n"
            )
            with self.subTest(char=ascii(char)):
                (hit,) = leakguard.check_diff(diff, terms(TERM))
                self.assertEqual(hit.where, "diff a.txt:2")

    def test_a_crlf_line_still_matches_at_its_end(self):
        anchored = leakguard.Term("pattern", "acme client$", "korapy.toml")
        diff = "+++ b/a.txt\r\n@@ -0,0 +1,2 @@\r\n+fine\r\n+for Acme Client\r\n"
        for term in (TERM, anchored):
            with self.subTest(kind=term.kind):
                (hit,) = leakguard.check_diff(diff, terms(term))
                self.assertEqual((hit.where, hit.excerpt), ("diff a.txt:2", "for Acme Client"))
                (hit,) = leakguard.check_body("fine\r\nfor Acme Client\r\n", terms(term))
                self.assertEqual((hit.line, hit.excerpt), (2, "for Acme Client"))

    def test_an_anchor_matches_beside_a_separator(self):
        for char in SEPARATORS:
            for text, line, column in (
                ("^acme client", f"xy{char}Acme Client z", 4),
                ("acme client$", f"xy Acme Client{char}z", 4),
                ("^acme client$", f"xy{char}z{char}Acme Client{char}z", 6),
            ):
                rule = terms(leakguard.Term("pattern", text, "korapy.toml"))
                diff = f"+++ b/a.txt\n@@ -0,0 +1,2 @@\n+a{char}b\n+{line}\n"
                found = (
                    leakguard.check_diff(diff, rule),
                    leakguard.check_body(f"a{char}b\n{line}\n", rule),
                    leakguard.check_messages([("abc123", f"a{char}b\n{line}")], rule),
                )
                for hits in found:
                    with self.subTest(char=ascii(char), rule=text, hits=hits):
                        self.assertEqual([(f.line, f.column) for f in hits], [(2, column)])

    def test_a_file_with_only_cr_endings_is_one_line_with_its_anchors(self):
        for text, column in (("acme client$", 5), ("^fine$", 17)):
            rule = terms(leakguard.Term("pattern", text, "korapy.toml"))
            diff = "+++ b/a.txt\n@@ -0,0 +1 @@\n+for Acme Client\rfine\rend\r\n"
            with self.subTest(rule=text):
                (hit,) = leakguard.check_diff(diff, rule)
                self.assertEqual((hit.where, hit.column), ("diff a.txt:1", column))

    def test_a_match_beside_a_separator_is_reported_once(self):
        plain = leakguard.Term("pattern", "acme client", "korapy.toml")
        for char in SEPARATORS:
            for term in (TERM, plain):
                line = f"x Acme Client{char}Acme Client"
                with self.subTest(char=ascii(char), kind=term.kind):
                    (match,) = leakguard.scan(line, terms(term))
                    self.assertEqual((match.line, match.column), (1, 3))

    def test_a_pattern_may_still_span_a_separator(self):
        spanning = leakguard.Term("pattern", r"acme\sclient", "korapy.toml")
        for char in SEPARATORS:
            with self.subTest(char=ascii(char)):
                (match,) = leakguard.scan(f"x Acme{char}Client", terms(spanning))
                self.assertEqual(match.column, 3)

    def test_undecodable_bytes_are_seen_wherever_the_scan_looks(self):
        term = leakguard.Term("term", "Caf\u00e9", "korapy.toml")
        for char in NOT_NEWLINES:
            with self.subTest(char=ascii(char)):
                diff = f"+++ b/a.txt\n@@ -0,0 +1,1 @@\n+x{char}\ufffd\n"
                self.assertTrue(leakguard.may_hide([], "", diff, [], terms(term)))

    def test_a_second_files_header_is_not_scanned_as_content(self):
        dashed = leakguard.Term("term", "acme-client", "korapy.toml")
        diff = (
            "diff --git a/a.txt b/a.txt\n"
            "--- a/a.txt\n"
            "+++ b/a.txt\n"
            "@@ -1,1 +1,1 @@\n"
            "-old\n"
            "+new\n"
            "diff --git a/acme-client.txt b/acme-client.txt\n"
            "--- a/acme-client.txt\n"
            "+++ b/acme-client.txt\n"
            "@@ -1,1 +1,1 @@\n"
            "-old\n"
            "+new\n"
        )
        self.assertEqual(leakguard.check_diff(diff, terms(dashed)), [])


class GuardTest(unittest.TestCase):
    def test_a_match_raises_with_exit_code_1(self):
        with self.assertRaises(leakguard.LeakError) as ctx:
            leakguard.guard_text("Acme Client lands", terms(TERM))
        self.assertEqual(ctx.exception.exit_code, 1)
        self.assertEqual(len(ctx.exception.findings), 1)

    def test_clean_text_passes(self):
        self.assertEqual(leakguard.guard_text("ordinary work", terms(TERM)), [])


class TermsFromTableTest(unittest.TestCase):
    def test_terms_from_the_table_match_a_fresh_read_without_reading_the_file(self):
        table = {"private": {"terms": ["Acme Client"], "patterns": ["acme-[0-9]+"]}}
        with tempfile.TemporaryDirectory(prefix="korapy-leak-") as ops:
            project_name = os.path.join(ops, "korapy.toml")
            with open(project_name, "w", encoding="utf-8") as handle:
                handle.write('[private]\nterms = ["Acme Client"]\npatterns = ["acme-[0-9]+"]\n')
            expected = leakguard.terms(ops, host="host-1", home="/users/someone", ops_name="ops")

            def no_read(path):
                raise AssertionError("the terms must come from the table, not the file")

            with unittest.mock.patch.object(settings, "_load", side_effect=no_read):
                found = leakguard.terms_from_table(
                    table,
                    ops,
                    host="host-1",
                    home="/users/someone",
                    ops_name="ops",
                    project_name=project_name,
                )
        self.assertEqual(
            [(term.kind, term.text, term.source) for term in found],
            [(term.kind, term.text, term.source) for term in expected],
        )

    def test_a_bad_pattern_from_the_table_is_a_configuration_error(self):
        table = {"private": {"patterns": ["acme-([0-9]+"]}}
        with self.assertRaisesRegex(settings.SettingsError, r"acme-\(\[0-9\]\+"):
            leakguard.terms_from_table(
                table,
                "/tmp/ops",
                host="host-1",
                home="/users/someone",
                ops_name="ops",
                project_name="korapy.toml",
            )

    def test_project_name_is_required(self):
        table = {"private": {"terms": ["Acme Client"]}}
        with self.assertRaises(TypeError):
            leakguard.terms_from_table(  # ty: ignore[missing-argument]
                table, "/tmp/ops", host="host-1", home="/users/someone", ops_name="ops"
            )

    def test_terms_without_a_root_match_the_empty_table_form(self):
        kwargs = {"host": "host-1.example.com", "home": "/users/someone", "ops_name": ""}
        self.assertEqual(
            leakguard.terms(None, **kwargs),
            leakguard.terms_from_table({}, None, project_name=settings.PROJECT_FILE, **kwargs),
        )


class PrivateSettingsTest(unittest.TestCase):
    def resolve(self, **kw):
        kw.setdefault("env", {})
        return settings.resolve(**kw)

    def test_private_terms_default_to_empty(self):
        self.assertEqual(self.resolve().private, settings.Private(terms=[], patterns=[]))

    def test_the_ops_file_may_list_terms_and_patterns(self):
        resolved = self.resolve(
            project={"private": {"terms": ["Acme Client"], "patterns": ["acme-[0-9]+"]}}
        )
        self.assertEqual(
            resolved.private, settings.Private(terms=["Acme Client"], patterns=["acme-[0-9]+"])
        )

    def test_a_bad_entry_is_an_error(self):
        for raw in (
            {"terms": "Acme"},
            {"terms": [3]},
            {"terms": [""]},
            {"patterns": [["x"]]},
            {"patterns": [""]},
        ):
            with self.subTest(raw=raw), self.assertRaises(settings.SettingsError):
                self.resolve(project={"private": raw})

    def test_a_bad_pattern_names_the_pattern(self):
        with self.assertRaisesRegex(settings.SettingsError, r"acme-\(\[0-9\]\+"):
            self.resolve(project={"private": {"patterns": ["acme-([0-9]+"]}})

    def test_the_host_config_must_not_take_private_terms(self):
        with self.assertRaisesRegex(settings.SettingsError, "'private.terms'"):
            self.resolve(host={"private": {"terms": ["Acme Client"]}})

    def test_a_repo_entry_must_not_take_private_terms(self):
        with self.assertRaisesRegex(settings.SettingsError, "'private.patterns'"):
            self.resolve(
                project={"repo": [{"name": "app", "private": {"patterns": ["acme-[0-9]+"]}}]}
            )

    def test_private_matches_the_from_table_form(self):
        with tempfile.TemporaryDirectory(prefix="korapy-leak-") as ops:
            project_name = os.path.join(ops, "korapy.toml")
            with open(project_name, "w", encoding="utf-8") as handle:
                handle.write('[private]\nterms = ["Acme Client"]\npatterns = ["acme-[0-9]+"]\n')
            self.assertEqual(
                settings.private(ops),
                settings.private_from_table(settings.read_project(ops), project_name),
            )

    def test_private_without_a_root_is_empty(self):
        self.assertEqual(settings.private(None), settings.Private(terms=[], patterns=[]))
        self.assertEqual(settings.private(""), settings.Private(terms=[], patterns=[]))


class NonAsciiTermInBinaryTest(unittest.TestCase):
    """Bytes that are not UTF-8 are normal in a binary file: they stand for no letter."""

    CJK = "\u9867\u5ba2"

    @staticmethod
    def diff(data):
        lines = b"".join(b"+" + line + b"\n" for line in data.split(b"\n"))
        return gitrun.decode(b"diff --git a/f b/f\n+++ b/f\n@@ -0,0 +1,9 @@\n" + lines)

    def check(self, data, *names):
        rules = [leakguard.Term("term", name, "korapy.toml") for name in names]
        diff = self.diff(data)
        self.assertTrue(leakguard.may_hide([], "", diff, [], rules))
        return [found.term.text for found in leakguard.check_diff(diff, rules)]

    def test_random_bytes_hold_no_term(self):
        noise = random.Random(2479).randbytes(200_000)
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x01\x00" + noise
        for data in (b"\x00" + noise, png):
            self.assertEqual(self.check(data, self.CJK, "\u017c\u00f3\u0142w", "\u00e9\u00e8"), [])

    def test_the_exact_spelling_is_found(self):
        for term, text in ((self.CJK, self.CJK), ("Caf\u00e9 Rouge", "CAF\u00c9 rouge")):
            with self.subTest(term=term):
                self.assertEqual(self.check(b"\x00\xff" + text.encode() + b"\xff", term), [term])

    def test_either_unicode_form_is_found(self):
        viet = "Ti\u1ebfn"
        spellings = [unicodedata.normalize(form, viet) for form in ("NFC", "NFD")]
        for term in spellings:
            for text in (*spellings, "ti\u00ea\u0301n", spellings[1].upper()):
                with self.subTest(term=ascii(term), text=ascii(text)):
                    self.assertEqual(self.check(b"\x00\xff" + text.encode(), term), [term])

    def test_a_decomposed_utf16_spelling_is_found(self):
        text = unicodedata.normalize("NFD", "Caf\u00e9").encode("utf-16-le")
        for form in ("NFC", "NFD"):
            term = unicodedata.normalize(form, "Caf\u00e9")
            with self.subTest(term=form):
                self.assertEqual(self.check(b"\xff\xfe" + text, term), [term])

    def test_a_utf16_spelling_is_found_when_its_bytes_decode(self):
        term = "Za\u017c\u0142"
        for codec in ("utf-16-le", "utf-16-be"):
            for text in (term, term.upper()):
                with self.subTest(codec=codec, text=ascii(text)):
                    data = b"\x00\xff\n" + text.encode(codec) + b"\x00\xff"
                    self.assertEqual(self.check(data, term), [term])

    def test_a_short_utf16_spelling_that_reads_as_letters_is_no_finding(self):
        term = "\u6162\u6364"
        self.assertEqual(term.encode("utf-16-le"), b"badc")
        self.assertEqual(self.check(b"\x00\xff badc", term), [])

    def test_a_utf16_spelling_with_undecodable_bytes_is_no_finding(self):
        term = "\u017c\u00f3\u0142w"
        raw = term.encode("utf-16-le")
        self.assertIn(b"\xf3", raw)
        for data in (raw, raw.replace(b"\xf3", b"\xff")):
            with self.subTest(data=data):
                self.assertEqual(self.check(b"\x00\xff " + data, term), [])

    def test_a_text_file_still_counts_an_undecodable_byte_as_a_letter(self):
        self.assertEqual(self.check(b"caf\xe9", "caf\u00e9"), ["caf\u00e9"])


if __name__ == "__main__":
    unittest.main()
