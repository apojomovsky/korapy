"""The accounts file and its quota readers, against a temp config dir.

Fake readers live here, in the test tree: nothing real, and no provider
names beyond provider-a/provider-b.
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from korapy import accounts, cli, deps


class OkReader:
    """A reader that reports one window."""

    def read(self, now):
        return accounts.Reading(windows={"weekly": accounts.Window(used_pct=10.0, resets_at=None)})

    def parse_limit_error(self, text, now):
        return None


class FailingReader:
    """A reader whose read fails at call time (not a configuration error)."""

    def read(self, now):
        raise accounts.ReaderError("provider-a: quota endpoint refused")

    def parse_limit_error(self, text, now):
        return None


class BrokenInitReader:
    """A reader that cannot even be built (a configuration error)."""

    def __init__(self):
        raise RuntimeError("missing argument")


def write_config(directory, text):
    with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
        handle.write(text)
    return directory


def config_with(text):
    directory = tempfile.mkdtemp(prefix="korapy-accounts-")
    return write_config(directory, text)


OK_FILE = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"
"""

FAIL_FILE = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:FailingReader"
"""


class MissingFile(unittest.TestCase):
    def test_a_missing_file_is_an_empty_pool(self):
        with tempfile.TemporaryDirectory(prefix="korapy-accounts-") as directory:
            self.assertEqual(accounts.providers(directory), [])
            self.assertEqual(accounts.check(directory), [])

    def test_providers_defaults_to_the_config_dir(self):
        with tempfile.TemporaryDirectory(prefix="korapy-accounts-") as directory:
            write_config(directory, OK_FILE)
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": directory}):
                found = accounts.providers()
        self.assertEqual([provider.name for provider in found], ["provider-a"])


class Loading(unittest.TestCase):
    def test_minimal_entries_take_the_defaults(self):
        found = accounts.providers(config_with(OK_FILE))
        self.assertEqual(len(found), 1)
        provider = found[0]
        self.assertEqual(provider.name, "provider-a")
        self.assertEqual(provider.reader, "tests.test_accounts:OkReader")
        self.assertEqual(provider.cooldown_s, 3600.0)
        self.assertEqual(provider.stale_after_s, 900.0)

    def test_durations_take_other_units(self):
        text = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"
cooldown = "90m"
stale_after = "2h"
"""
        (provider,) = accounts.providers(config_with(text))
        self.assertEqual(provider.cooldown_s, 90 * 60.0)
        self.assertEqual(provider.stale_after_s, 2 * 3600.0)

    def test_durations_take_bare_seconds(self):
        text = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"
cooldown = 30
stale_after = 45
"""
        (provider,) = accounts.providers(config_with(text))
        self.assertEqual(provider.cooldown_s, 30.0)
        self.assertEqual(provider.stale_after_s, 45.0)

    def test_two_providers_load_in_order(self):
        text = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"

[[provider]]
name = "provider-b"
reader = "tests.test_accounts:OkReader"
cooldown = "2h"
"""
        found = accounts.providers(config_with(text))
        self.assertEqual([provider.name for provider in found], ["provider-a", "provider-b"])
        self.assertEqual(found[1].cooldown_s, 2 * 3600.0)


class BadFiles(unittest.TestCase):
    def test_bad_toml_is_a_configuration_error(self):
        directory = config_with("[[provider]\nname = \n")
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)

    def test_a_singular_provider_table_is_a_configuration_error(self):
        directory = config_with('[provider]\nname = "provider-a"\n')
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        self.assertTrue(accounts.check(directory))

    def test_duplicate_names_are_a_configuration_error(self):
        text = """\
[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"

[[provider]]
name = "provider-a"
reader = "tests.test_accounts:OkReader"
"""
        directory = config_with(text)
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        problems = accounts.check(directory)
        self.assertTrue(problems)
        self.assertIn("provider-a", problems[0])

    def test_a_bad_duration_is_a_configuration_error(self):
        text = OK_FILE + 'cooldown = "soon"\n'
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(config_with(text))

    def test_a_negative_duration_is_a_configuration_error(self):
        text = OK_FILE + 'cooldown = "-1h"\n'
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(config_with(text))

    def test_a_missing_name_is_a_configuration_error(self):
        text = '[[provider]]\nreader = "tests.test_accounts:OkReader"\n'
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(config_with(text))

    def test_an_unknown_key_is_a_configuration_error(self):
        text = OK_FILE + "cooldown_s = 60\n"
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(config_with(text))


class Readers(unittest.TestCase):
    def test_load_reader_builds_the_named_class(self):
        reader = accounts.load_reader("tests.test_accounts:OkReader")
        reading = reader.read(1700000000.0)
        self.assertEqual(reading.windows["weekly"].used_pct, 10.0)
        self.assertIsNone(reader.parse_limit_error("nope", 1700000000.0))

    def test_load_reader_rejects_an_entry_without_a_colon(self):
        with self.assertRaises(accounts.AccountsError):
            accounts.load_reader("tests.test_accounts")

    def test_load_reader_rejects_a_missing_module(self):
        with self.assertRaises(accounts.AccountsError):
            accounts.load_reader("no.such.module:Reader")

    def test_load_reader_rejects_a_missing_class(self):
        with self.assertRaises(accounts.AccountsError):
            accounts.load_reader("tests.test_accounts:NoSuchReader")

    def test_load_reader_rejects_a_failing_constructor(self):
        with self.assertRaises(accounts.AccountsError):
            accounts.load_reader("tests.test_accounts:BrokenInitReader")

    def test_a_reader_error_is_not_a_configuration_error(self):
        reader = accounts.load_reader("tests.test_accounts:FailingReader")
        with self.assertRaises(accounts.ReaderError):
            reader.read(1700000000.0)

    def test_check_imports_but_never_calls_read(self):
        self.assertEqual(accounts.check(config_with(OK_FILE)), [])
        self.assertEqual(accounts.check(config_with(FAIL_FILE)), [])

    def test_check_names_a_reader_that_does_not_import(self):
        text = OK_FILE.replace("tests.test_accounts:OkReader", "no.such.module:Reader")
        problems = accounts.check(config_with(text))
        self.assertEqual(len(problems), 1)
        self.assertIn("provider-a", problems[0])

    def test_a_module_that_raises_at_import_is_a_configuration_error(self):
        name = "korapy_boom_reader_for_test"
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, f"{name}.py"), "w", encoding="utf-8") as handle:
            handle.write("raise RuntimeError('boom at import')\n")
        sys.path.insert(0, directory)
        try:
            with self.assertRaises(accounts.AccountsError):
                accounts.load_reader(f"{name}:Reader")
            text = OK_FILE.replace("tests.test_accounts:OkReader", f"{name}:Reader")
            problems = accounts.check(config_with(text))
            self.assertEqual(len(problems), 1)
            self.assertIn("provider-a", problems[0])
        finally:
            sys.path.remove(directory)
            sys.modules.pop(name, None)


class ExitCode(unittest.TestCase):
    def run_deps(self, config_text):
        outputs = {d.probe[0]: f"{d.name} 1.0 Linger=yes systemd 255" for d in deps.load()}
        outputs["uv"] = "uv 0.13.5"
        outputs["muse"] = "muse 1.4.0"

        def probe(argv, paths):
            return outputs.get(argv[0])

        with tempfile.TemporaryDirectory(prefix="korapy-accounts-") as directory:
            write_config(directory, config_text)
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.dict(os.environ, {"KORAPY_CONFIG": directory}),
                mock.patch.object(deps, "run_probe", probe),
                redirect_stdout(out),
                mock.patch("sys.stderr", err),
            ):
                code = cli.main(["deps"])
        return code, out.getvalue(), err.getvalue()

    def test_a_broken_accounts_file_fails_deps_with_exit_4(self):
        text = OK_FILE + OK_FILE.replace("tests.test_accounts:OkReader", "x:y")
        code, out, err = self.run_deps(text)
        self.assertEqual(code, 4)
        self.assertIn("provider-a", err)

    def test_a_reader_that_does_not_import_fails_deps_with_exit_4(self):
        text = OK_FILE.replace("tests.test_accounts:OkReader", "no.such.module:Reader")
        code, out, err = self.run_deps(text)
        self.assertEqual(code, 4)
        self.assertIn("provider-a", err)

    def test_a_good_accounts_file_keeps_deps_at_0(self):
        code, out, err = self.run_deps(OK_FILE)
        self.assertEqual(code, 0)
        self.assertEqual(err, "")

    def test_a_missing_reader_path_fails_deps_with_exit_4(self):
        missing = os.path.join(tempfile.mkdtemp(prefix="korapy-accounts-"), "no-such-readers")
        code, _, err = self.run_deps(f'reader_path = ["{missing}"]\n' + OK_FILE)
        self.assertEqual(code, 4)
        self.assertIn(missing, err)


FAKE_READER_MODULE = '''\
from korapy import accounts


class PathReader:
    """A reader that reports one window."""

    def read(self, now):
        return accounts.Reading(windows={"weekly": accounts.Window(used_pct=10.0, resets_at=None)})

    def parse_limit_error(self, text, now):
        return None
'''


def write_reader_module(directory, name="fakereader"):
    with open(os.path.join(directory, f"{name}.py"), "w", encoding="utf-8") as handle:
        handle.write(FAKE_READER_MODULE)
    return directory


SIBLING_HELPER_MODULE = """\
MARKER = "sibling-ok"
"""

SIBLING_READER_MODULE = '''\
from korapy import accounts


class SiblingReader:
    """A reader whose constructor imports a sibling top-level module."""

    def __init__(self):
        import sibling_helper

        self.marker = sibling_helper.MARKER

    def read(self, now):
        return accounts.Reading(windows={"weekly": accounts.Window(used_pct=10.0, resets_at=None)})

    def parse_limit_error(self, text, now):
        return None
'''

SHADOW_READER_MODULE = '''\
import shadowed
from korapy import accounts


class ShadowReader:
    """A reader that reports the shadowed module's value."""

    def read(self, now):
        return accounts.Reading(
            windows={"weekly": accounts.Window(used_pct=shadowed.USED, resets_at=None)}
        )

    def parse_limit_error(self, text, now):
        return None
'''


def write_module(directory, name, source):
    with open(os.path.join(directory, f"{name}.py"), "w", encoding="utf-8") as handle:
        handle.write(source)
    return directory


def config_with_reader_path(readers_dir, reader="fakereader:PathReader", name="provider-a"):
    directory = tempfile.mkdtemp(prefix="korapy-accounts-")
    with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
        handle.write(
            f'reader_path = ["{readers_dir}"]\n[[provider]]\nname = "{name}"\nreader = "{reader}"\n'
        )
    return directory


class ReaderPath(unittest.TestCase):
    def test_a_reader_on_reader_path_loads_with_no_sys_path_setup(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_reader_module(readers)
        directory = config_with_reader_path(readers)
        before = list(sys.path)
        try:
            self.assertNotIn(readers, sys.path)
            reader = accounts.load_reader("fakereader:PathReader", directory)
            reading = reader.read(1700000000.0)
            self.assertEqual(reading.windows["weekly"].used_pct, 10.0)
            self.assertEqual(accounts.check(directory), [])
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_loading_restores_sys_path_on_failure(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        directory = config_with_reader_path(readers, reader="fakereader:NoSuchReader")
        before = list(sys.path)
        try:
            with self.assertRaises(accounts.AccountsError):
                accounts.load_reader("fakereader:NoSuchReader", directory)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_check_restores_sys_path(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_reader_module(readers)
        directory = config_with_reader_path(readers)
        before = list(sys.path)
        try:
            self.assertEqual(accounts.check(directory), [])
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_a_tilde_entry_expands(self):
        home = tempfile.mkdtemp(prefix="korapy-home-")
        readers = os.path.join(home, "readers")
        os.makedirs(readers)
        write_reader_module(readers)
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                'reader_path = ["~/readers"]\n'
                '[[provider]]\nname = "provider-a"\nreader = "fakereader:PathReader"\n'
            )
        before = list(sys.path)
        try:
            with mock.patch.dict(os.environ, {"HOME": home}):
                reader = accounts.load_reader("fakereader:PathReader", directory)
                self.assertEqual(reader.read(1700000000.0).windows["weekly"].used_pct, 10.0)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_a_relative_entry_is_a_configuration_error(self):
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                'reader_path = ["ops/readers"]\n'
                '[[provider]]\nname = "provider-a"\nreader = "fakereader:PathReader"\n'
            )
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        problems = accounts.check(directory)
        self.assertEqual(len(problems), 1)
        self.assertIn("ops/readers", problems[0])

    def test_a_missing_reader_path_is_reported_naming_it(self):
        missing = os.path.join(tempfile.mkdtemp(prefix="korapy-accounts-"), "no-such-readers")
        directory = config_with_reader_path(missing)
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        problems = accounts.check(directory)
        self.assertEqual(len(problems), 1)
        self.assertIn(missing, problems[0])

    def test_a_non_list_reader_path_is_a_configuration_error(self):
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write('reader_path = "/tmp/readers"\n')
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        self.assertTrue(accounts.check(directory))

    def test_a_non_string_reader_path_entry_is_a_configuration_error(self):
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write("reader_path = [42]\n")
        with self.assertRaises(accounts.AccountsError):
            accounts.providers(directory)
        self.assertTrue(accounts.check(directory))

    def test_doctor_load_readers_uses_reader_path(self):
        from korapy import doctor

        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_reader_module(readers)
        directory = config_with_reader_path(readers)
        before = list(sys.path)
        try:
            self.assertEqual(doctor.load_readers(directory), [])
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_a_constructor_may_import_a_sibling_module_from_reader_path(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_module(readers, "sibling_helper", SIBLING_HELPER_MODULE)
        write_module(readers, "siblingreader", SIBLING_READER_MODULE)
        directory = config_with_reader_path(readers, reader="siblingreader:SiblingReader")
        before = list(sys.path)
        try:
            reader = accounts.load_reader("siblingreader:SiblingReader", directory)
            self.assertEqual(getattr(reader, "marker"), "sibling-ok")
            self.assertEqual(reader.read(1700000000.0).windows["weekly"].used_pct, 10.0)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("siblingreader", None)
            sys.modules.pop("sibling_helper", None)

    def test_load_reader_reuses_already_resolved_dirs(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_reader_module(readers)
        missing = os.path.join(tempfile.mkdtemp(prefix="korapy-accounts-"), "no-such-dir")
        before = list(sys.path)
        try:
            reader = accounts.load_reader("fakereader:PathReader", missing, reader_dirs=[readers])
            self.assertEqual(reader.read(1700000000.0).windows["weekly"].used_pct, 10.0)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_earlier_reader_path_entries_shadow_later_ones(self):
        first = tempfile.mkdtemp(prefix="korapy-readers-first-")
        second = tempfile.mkdtemp(prefix="korapy-readers-second-")
        write_module(first, "shadowed", "USED = 10.0\n")
        write_module(second, "shadowed", "USED = 90.0\n")
        write_module(first, "shadowreader", SHADOW_READER_MODULE)
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                f'reader_path = ["{first}", "{second}"]\n'
                '[[provider]]\nname = "provider-a"\nreader = "shadowreader:ShadowReader"\n'
            )
        before = list(sys.path)
        try:
            reader = accounts.load_reader("shadowreader:ShadowReader", directory)
            self.assertEqual(reader.read(1700000000.0).windows["weekly"].used_pct, 10.0)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("shadowreader", None)
            sys.modules.pop("shadowed", None)

    def test_a_dollar_var_entry_expands(self):
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        write_reader_module(readers)
        directory = tempfile.mkdtemp(prefix="korapy-accounts-")
        with open(os.path.join(directory, "accounts.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                'reader_path = ["$KORAPY_TEST_READERS"]\n'
                '[[provider]]\nname = "provider-a"\nreader = "fakereader:PathReader"\n'
            )
        before = list(sys.path)
        try:
            with mock.patch.dict(os.environ, {"KORAPY_TEST_READERS": readers}):
                reader = accounts.load_reader("fakereader:PathReader", directory)
                self.assertEqual(reader.read(1700000000.0).windows["weekly"].used_pct, 10.0)
        finally:
            self.assertEqual(list(sys.path), before)
            sys.modules.pop("fakereader", None)

    def test_an_unreadable_reader_path_is_a_configuration_error(self):
        if os.geteuid() == 0:
            self.skipTest("root reads everything")
        readers = tempfile.mkdtemp(prefix="korapy-readers-")
        os.chmod(readers, 0)
        try:
            directory = config_with_reader_path(readers)
            with self.assertRaises(accounts.AccountsError):
                accounts.providers(directory)
            problems = accounts.check(directory)
            self.assertEqual(len(problems), 1)
            self.assertIn(readers, problems[0])
        finally:
            os.chmod(readers, 0o755)

    def test_doctor_names_a_bad_reader_path(self):
        from korapy import doctor

        missing = os.path.join(tempfile.mkdtemp(prefix="korapy-accounts-"), "no-such-readers")
        directory = config_with_reader_path(missing)
        errors = doctor.load_readers(directory)
        self.assertEqual(len(errors), 1)
        self.assertIn(missing, errors[0][2])


class ErrorNote(unittest.TestCase):
    """The one-line failure note readers raise with (ticket 2186).

    A reader that catches every subprocess failure into one constant
    message hides whether the binary is missing, too slow or
    unreadable. The note keeps the exception class and a short safe
    detail instead, so distinct causes read distinctly.
    """

    WHAT = "muse usage did not run"

    def test_a_timeout_keeps_its_class_and_deadline(self):
        err = subprocess.TimeoutExpired(["muse", "usage", "--json"], 30)
        note = accounts.error_note(self.WHAT, err)
        self.assertIn("TimeoutExpired", note)
        self.assertIn("30", note)
        self.assertNotIn("\n", note)
        self.assertTrue(note.startswith(self.WHAT))

    def test_a_timeout_without_a_deadline_still_names_its_cause(self):
        for timeout in (None, float("inf"), float("nan"), "soon", True):
            with self.subTest(timeout=timeout):
                err = subprocess.TimeoutExpired(["muse", "usage", "--json"], timeout)  # ty: ignore[invalid-argument-type]
                note = accounts.error_note(self.WHAT, err)
                self.assertTrue(note.startswith(f"{self.WHAT}: TimeoutExpired"))
                self.assertNotIn("after", note)
                self.assertTrue(note.strip())

    def test_distinct_failures_read_distinctly(self):
        notes = {
            accounts.error_note(self.WHAT, FileNotFoundError("muse")),
            accounts.error_note(self.WHAT, OSError("muse")),
            accounts.error_note(
                self.WHAT, subprocess.TimeoutExpired(["muse", "usage", "--json"], 30)
            ),
        }
        self.assertEqual(len(notes), 3)
        for note in notes:
            self.assertTrue(note.strip())

    def test_an_empty_message_still_names_its_class(self):
        note = accounts.error_note(self.WHAT, ValueError())
        self.assertIn("ValueError", note)
        self.assertTrue(note.strip())

    def test_a_missing_binary_names_the_scrubbed_path(self):
        home = "/tmp/korapy-2186-home-xyz"
        missing = os.path.join(home, ".local", "bin", "muse")
        with mock.patch.dict(os.environ, {"HOME": home}):
            note = accounts.error_note(
                self.WHAT, FileNotFoundError(2, "No such file or directory", missing)
            )
        self.assertIn("FileNotFoundError", note)
        self.assertNotIn(home, note)
        self.assertIn("~", note)

    def test_an_environment_value_never_reaches_the_note(self):
        secret = "korapy-test-secret-2186-xyz"
        with mock.patch.dict(os.environ, {"KORAPY_TEST_SECRET": secret}):
            note = accounts.error_note(self.WHAT, OSError(f"usage refused for {secret}"))
        self.assertNotIn(secret, note)

    def test_a_long_note_is_one_short_line(self):
        note = accounts.error_note(self.WHAT, ValueError("one\ntwo\n" + "x" * 500))
        self.assertNotIn("\n", note)
        self.assertLessEqual(len(note), 300)

    def test_a_blank_context_still_reads(self):
        note = accounts.error_note("", ValueError("boom"))
        self.assertIn("ValueError", note)
        self.assertIn("boom", note)

    def test_another_local_accounts_home_is_hidden(self):
        other = "/accounts/svc"
        missing = other + "/.local/bin/muse"
        entries = [mock.Mock(pw_dir=other)]
        with mock.patch("pwd.getpwall", return_value=entries):
            note = accounts.error_note(
                self.WHAT, FileNotFoundError(2, "No such file or directory", missing)
            )
        self.assertIn("FileNotFoundError", note)
        self.assertNotIn(missing, note)
        self.assertNotIn(other, note)
        self.assertIn("~", note)

    def test_an_unreadable_account_database_still_reads(self):
        with mock.patch("pwd.getpwall", side_effect=OSError("no database")):
            note = accounts.error_note(self.WHAT, ValueError("boom"))
        self.assertIn("ValueError", note)
        self.assertIn("boom", note)

    def test_a_short_environment_value_stays_so_words_survive(self):
        fragment = "korapy7"
        self.assertLess(len(fragment), accounts.ERROR_NOTE_MIN_SECRET)
        with mock.patch.dict(os.environ, {"KORAPY_TEST_FRAGMENT": fragment}):
            note = accounts.error_note(self.WHAT, OSError(f"usage refused for {fragment}"))
        self.assertIn(fragment, note)

    def test_a_raising_context_still_names_its_class(self):
        class BadStr:
            def __str__(self):
                raise RuntimeError("no string form")

        note = accounts.error_note(BadStr(), ValueError("boom"))
        self.assertIn("ValueError", note)
        self.assertTrue(note.strip())


class PublicPathHelper(unittest.TestCase):
    def test_the_reader_path_helper_has_a_public_spelling(self):
        self.assertIs(accounts.with_reader_path, accounts._with_reader_path)

    def test_the_note_scrub_has_a_public_spelling(self):
        self.assertIs(accounts.scrub_note, accounts._scrub_note)

    def test_the_public_helper_prepends_and_restores(self):
        marker = os.path.join(tempfile.mkdtemp(prefix="korapy-path-"), "readers")
        before = list(sys.path)
        with accounts.with_reader_path([marker]):
            self.assertEqual(sys.path[0], marker)
        self.assertEqual(list(sys.path), before)

    def test_the_public_helper_restores_on_failure(self):
        before = list(sys.path)
        with self.assertRaises(RuntimeError):
            with accounts.with_reader_path(["/nonexistent-korapy-readers"]):
                raise RuntimeError("boom")
        self.assertEqual(list(sys.path), before)

    def test_only_accounts_touches_sys_path(self):
        root = os.path.join(os.path.dirname(__file__), "..", "src", "korapy")
        offenders = []
        for name in sorted(os.listdir(root)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                if "sys.path" in handle.read() and name != "accounts.py":
                    offenders.append(name)
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
