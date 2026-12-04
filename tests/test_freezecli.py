"""The `korapy freeze` verb: hold the loop while agents drain. Fakes only.

The drain listing, the clock and the sleep arrive through injected
seams; the freeze and pause files live in temporary directories, never
the real state dir. No units, no tracker, no subprocess.
"""

import argparse
import io
import json
import os
import tempfile
import unittest

from korapy import freezecli


def start_args(until=(), reason="sweep"):
    return argparse.Namespace(freeze_verb="start", until=list(until), reason=reason)


def end_args():
    return argparse.Namespace(freeze_verb="end")


def files(tmp):
    return {
        "freeze_file": os.path.join(tmp, "drive.freeze"),
        "pause_file": os.path.join(tmp, "drive.pause"),
    }


def scripted(counts, sleeps):
    live = iter(counts)

    def live_total():
        return next(live)

    def sleep(seconds):
        sleeps.append(seconds)

    return live_total, sleep


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


class FreezeStartTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-freeze-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def run_start(self, args, counts, now=2000.0):
        out, err, sleeps = io.StringIO(), io.StringIO(), []
        live_total, sleep = scripted(counts, sleeps)
        code = freezecli.cmd_freeze(
            args,
            live_total=live_total,
            sleep=sleep,
            now=now,
            out=out,
            err=err,
            **self.paths,
        )
        return code, out.getvalue(), err.getvalue(), sleeps

    def test_start_writes_both_files_and_reports_frozen(self):
        code, out, _, sleeps = self.run_start(start_args(), [0])
        self.assertEqual(code, 0)
        self.assertIn("frozen", out)
        self.assertEqual(sleeps, [])
        record = read_json(self.paths["freeze_file"])
        self.assertEqual(record["reason"], "sweep")
        self.assertEqual(record["until"], [])
        self.assertTrue(record["owned_pause"])
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "frozen: sweep\n")

    def test_start_records_its_until_tickets(self):
        code, _, _, _ = self.run_start(start_args(until=["app#7", "app#8"]), [0])
        self.assertEqual(code, 0)
        record = read_json(self.paths["freeze_file"])
        self.assertEqual(record["until"], ["app#7", "app#8"])

    def test_start_waits_one_pass_per_live_report(self):
        code, out, _, sleeps = self.run_start(start_args(), [2, 1, 0])
        self.assertEqual(code, 0)
        self.assertEqual(len(sleeps), 2)
        self.assertIn("2", out)
        self.assertIn("1", out)

    def test_start_refuses_when_a_freeze_is_already_active(self):
        with open(self.paths["freeze_file"], "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"reason": "x"}) + "\n")
        code, out, _, sleeps = self.run_start(start_args(), [0])
        self.assertEqual(code, 2)
        self.assertEqual(sleeps, [])
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_start_leaves_an_operator_pause_file_alone(self):
        with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        code, _, _, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 0)
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")
        self.assertFalse(read_json(self.paths["freeze_file"])["owned_pause"])

    def test_start_adopts_an_operator_pause_written_after_the_check(self):
        from unittest import mock

        from korapy import freeze

        real_write = freeze.write_freeze

        def intervening(path, **kwargs):
            result = real_write(path, **kwargs)
            if not os.path.exists(self.paths["pause_file"]):
                with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
                    handle.write("operator break\n")
            return result

        with mock.patch.object(freeze, "write_freeze", intervening):
            code, _, _, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 0)
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")
        self.assertFalse(read_json(self.paths["freeze_file"])["owned_pause"])
        out, err_io = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(end_args(), out=out, err=err_io, **self.paths)
        err = err_io.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("left in place", err)
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))

    def test_start_creates_the_pause_with_a_plain_file_mode(self):
        code, _, _, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 0)
        mode = os.stat(self.paths["pause_file"]).st_mode
        self.assertEqual(mode & 0o111, 0)
        self.assertEqual(mode & 0o600, 0o600)

    def test_start_freeze_file_keeps_owner_only_mode(self):
        code, _, _, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 0)
        mode = os.stat(self.paths["freeze_file"]).st_mode
        self.assertEqual(mode & 0o777, 0o600)

    def test_pause_write_failure_leaves_no_orphan_pause(self):
        from unittest import mock

        real_fdopen = os.fdopen

        class FailingHandle:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def write(self, text):
                raise OSError("disk full")

        def failing_fdopen(fd, *args, **kwargs):
            if kwargs.get("encoding") == "utf-8":
                os.close(fd)
                return FailingHandle()
            return real_fdopen(fd, *args, **kwargs)

        with mock.patch("os.fdopen", failing_fdopen):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("disk full", err)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_pause_write_and_first_removal_failure_still_rolls_back(self):
        from unittest import mock

        real_fdopen = os.fdopen
        real_remove = os.remove
        attempts = {"pause": 0}

        class FailingHandle:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def write(self, text):
                raise OSError("disk full")

        def failing_fdopen(fd, *args, **kwargs):
            if kwargs.get("encoding") == "utf-8":
                os.close(fd)
                return FailingHandle()
            return real_fdopen(fd, *args, **kwargs)

        def flaky_remove(path, *args, **kwargs):
            if path == self.paths["pause_file"]:
                attempts["pause"] += 1
                if attempts["pause"] == 1:
                    raise OSError("pause busy")
            return real_remove(path, *args, **kwargs)

        with (
            mock.patch("os.fdopen", failing_fdopen),
            mock.patch("os.remove", flaky_remove),
        ):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("disk full", err)
        self.assertGreaterEqual(attempts["pause"], 2)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_pause_partial_write_still_rolls_back(self):
        from unittest import mock

        real_fdopen = os.fdopen
        real_remove = os.remove
        attempts = {"pause": 0}

        class PartialHandle:
            def __init__(self, fd):
                self._fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                return False

            def write(self, text):
                os.write(self._fd, text[:-1].encode("utf-8"))
                raise OSError("disk full")

        def partial_fdopen(fd, *args, **kwargs):
            if kwargs.get("encoding") == "utf-8":
                return PartialHandle(fd)
            return real_fdopen(fd, *args, **kwargs)

        def flaky_remove(path, *args, **kwargs):
            if path == self.paths["pause_file"]:
                attempts["pause"] += 1
                if attempts["pause"] == 1:
                    raise OSError("pause busy")
            return real_remove(path, *args, **kwargs)

        with (
            mock.patch("os.fdopen", partial_fdopen),
            mock.patch("os.remove", flaky_remove),
        ):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("disk full", err)
        self.assertGreaterEqual(attempts["pause"], 2)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_pause_fdopen_failure_closes_fd_and_leaves_no_orphan(self):
        from unittest import mock

        real_fdopen = os.fdopen
        real_open = os.open
        opened = []

        def tracking_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if path == self.paths["pause_file"]:
                opened.append(fd)
            return fd

        def raising_fdopen(fd, *args, **kwargs):
            if kwargs.get("encoding") == "utf-8":
                raise OSError("fd table full")
            return real_fdopen(fd, *args, **kwargs)

        with (
            mock.patch("os.open", tracking_open),
            mock.patch("os.fdopen", raising_fdopen),
        ):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("fd table full", err)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_pause_fdopen_failure_suppresses_close_and_remove_errors(self):
        from unittest import mock

        real_fdopen = os.fdopen
        real_open = os.open
        real_close = os.close
        real_remove = os.remove
        opened = []
        close_attempts = {"pause": 0}
        remove_attempts = {"pause": 0}

        def tracking_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if path == self.paths["pause_file"]:
                opened.append(fd)
            return fd

        def raising_fdopen(fd, *args, **kwargs):
            if kwargs.get("encoding") == "utf-8":
                raise OSError("fd table full")
            return real_fdopen(fd, *args, **kwargs)

        def flaky_close(fd, *args, **kwargs):
            if opened and fd == opened[0]:
                close_attempts["pause"] += 1
                if close_attempts["pause"] == 1:
                    try:
                        real_close(fd)
                    except OSError:
                        pass
                    raise OSError("close busy")
            return real_close(fd, *args, **kwargs)

        def flaky_remove(path, *args, **kwargs):
            if path == self.paths["pause_file"]:
                remove_attempts["pause"] += 1
                if remove_attempts["pause"] == 1:
                    raise OSError("pause busy")
            return real_remove(path, *args, **kwargs)

        with (
            mock.patch("os.open", tracking_open),
            mock.patch("os.fdopen", raising_fdopen),
            mock.patch("os.close", flaky_close),
            mock.patch("os.remove", flaky_remove),
        ):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("fd table full", err)
        self.assertNotIn("close busy", err)
        self.assertNotIn("pause busy", err)
        self.assertEqual(close_attempts["pause"], 1)
        self.assertGreaterEqual(remove_attempts["pause"], 2)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))
        self.assertEqual(len(opened), 1)
        with self.assertRaises(OSError):
            os.fstat(opened[0])

    def test_adoption_rewrite_failure_rolls_back_and_keeps_operator_pause(self):
        from unittest import mock

        from korapy import freeze

        real_write = freeze.write_freeze
        calls = {"count": 0}

        def flaky(path, **kwargs):
            calls["count"] += 1
            if calls["count"] == 2:
                raise OSError("cannot rewrite the freeze")
            result = real_write(path, **kwargs)
            if not os.path.exists(self.paths["pause_file"]):
                with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
                    handle.write("operator break\n")
            return result

        with mock.patch.object(freeze, "write_freeze", flaky):
            code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(calls["count"], 2)
        self.assertEqual(code, 4)
        self.assertIn("cannot rewrite the freeze", err)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")

    def test_start_refuses_a_bad_until_ref(self):
        code, _, err, sleeps = self.run_start(start_args(until=["bogus"]), [0])
        self.assertEqual(code, 4)
        self.assertIn("bogus", err)
        self.assertEqual(sleeps, [])
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_drain_failure_rolls_the_start_back(self):
        from korapy import units

        def failing():
            raise units.Unreachable("cannot list units: boom")

        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(
            start_args(),
            live_total=failing,
            sleep=lambda seconds: None,
            now=2000.0,
            out=out,
            err=err,
            **self.paths,
        )
        self.assertEqual(code, 3)
        self.assertIn("rolled back", err.getvalue())
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_pause_write_failure_rolls_back_the_freeze(self):
        blocker = os.path.join(self.tmp.name, "blocker")
        with open(blocker, "w", encoding="utf-8") as handle:
            handle.write("in the way\n")
        self.paths["pause_file"] = os.path.join(blocker, "drive.pause")
        code, _, err, _ = self.run_start(start_args(), [0])
        self.assertEqual(code, 4)
        self.assertIn("freeze", err)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))

    def test_stale_check_loses_a_concurrent_start_without_clobbering(self):
        from unittest import mock

        from korapy import freeze

        freeze.write_freeze(
            self.paths["freeze_file"],
            reason="rival sweep",
            until=["app#9"],
            now=1000.0,
            owned_pause=True,
        )
        with mock.patch("os.path.exists", return_value=False):
            code, _, err, sleeps = self.run_start(start_args(until=["app#7"]), [0])
        self.assertEqual(code, 2)
        self.assertIn("already active", err)
        self.assertEqual(sleeps, [])
        record = read_json(self.paths["freeze_file"])
        self.assertEqual(record["reason"], "rival sweep")
        self.assertEqual(record["until"], ["app#9"])
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_unexpected_drain_error_rolls_back_with_exit_3(self):
        def broken():
            raise RuntimeError("boom")

        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(
            start_args(),
            live_total=broken,
            sleep=lambda seconds: None,
            now=2000.0,
            out=out,
            err=err,
            **self.paths,
        )
        self.assertEqual(code, 3)
        self.assertIn("boom", err.getvalue())
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_drain_failure_keeps_an_operator_pause(self):
        from korapy import units

        def failing():
            raise units.Unreachable("cannot list units: boom")

        with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(
            start_args(),
            live_total=failing,
            sleep=lambda seconds: None,
            now=2000.0,
            out=out,
            err=err,
            **self.paths,
        )
        self.assertEqual(code, 3)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")

    def test_rollback_keeps_a_prefix_colliding_operator_pause(self):
        from unittest import mock

        from korapy import freeze, units

        def intervening(live_total, *, sleep, out):
            with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
                handle.write("frozen")
            raise units.Unreachable("cannot list units: boom")

        with mock.patch.object(freeze, "drain", intervening):
            out, err = io.StringIO(), io.StringIO()
            code = freezecli.cmd_freeze(
                start_args(),
                live_total=lambda: 0,
                sleep=lambda seconds: None,
                now=2000.0,
                out=out,
                err=err,
                **self.paths,
            )
        self.assertEqual(code, 3)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "frozen")


class FreezeEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-freeze-cli-")
        self.addCleanup(self.tmp.cleanup)
        self.paths = files(self.tmp.name)

    def run_end(self):
        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(end_args(), out=out, err=err, **self.paths)
        return code, out.getvalue(), err.getvalue()

    def start_owned(self):
        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(
            start_args(),
            live_total=lambda: 0,
            sleep=lambda s: None,
            now=2000.0,
            out=out,
            err=err,
            **self.paths,
        )
        self.assertEqual(code, 0)

    def test_end_without_a_freeze_is_nothing_to_do(self):
        code, out, _ = self.run_end()
        self.assertEqual(code, 1)
        self.assertIn("no freeze", out)

    def test_end_removes_the_freeze_and_its_pause(self):
        self.start_owned()
        code, out, _ = self.run_end()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        self.assertFalse(os.path.exists(self.paths["pause_file"]))

    def test_end_without_a_pause_file_still_resumes(self):
        self.start_owned()
        os.remove(self.paths["pause_file"])
        code, out, _ = self.run_end()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))

    def test_end_leaves_an_operator_pause_file_in_place(self):
        self.start_owned()
        with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        with open(self.paths["freeze_file"], encoding="utf-8") as handle:
            record = json.load(handle)
        record["owned_pause"] = False
        with open(self.paths["freeze_file"], "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")
        code, _, err = self.run_end()
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))
        with open(self.paths["pause_file"], encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "operator break\n")
        self.assertIn("left in place", err)

    def test_end_beside_a_removed_operator_pause_resumes_quietly(self):
        with open(self.paths["pause_file"], "w", encoding="utf-8") as handle:
            handle.write("operator break\n")
        out, err = io.StringIO(), io.StringIO()
        code = freezecli.cmd_freeze(
            start_args(),
            live_total=lambda: 0,
            sleep=lambda s: None,
            now=2000.0,
            out=out,
            err=err,
            **self.paths,
        )
        self.assertEqual(code, 0)
        os.remove(self.paths["pause_file"])
        code, out_text, err_text = self.run_end()
        self.assertEqual(code, 0)
        self.assertIn("resumed", out_text)
        self.assertNotIn("remove it by hand", err_text)
        self.assertFalse(os.path.exists(self.paths["freeze_file"]))

    def test_end_with_a_corrupt_freeze_is_a_usage_error(self):
        self.start_owned()
        with open(self.paths["freeze_file"], "w", encoding="utf-8") as handle:
            handle.write("{not json")
        code, _, err = self.run_end()
        self.assertEqual(code, 4)
        self.assertIn("freeze", err)
        self.assertTrue(os.path.exists(self.paths["freeze_file"]))


if __name__ == "__main__":
    unittest.main()
