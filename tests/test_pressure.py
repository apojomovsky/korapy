"""Host pressure: load per CPU and memory availability, saturation backoff.

A saturated reading refuses new launches (exit 75) even when shares are
free; an unknown reading never blocks. Tests inject fixture text and fake
seams; only ``production_read`` touches ``/proc`` and it never does here.
"""

import unittest
from unittest import mock

from korapy import pressure as P
from korapy import resources as R

LOADAVG = "0.80 0.60 0.40 1/200 12345\n"

MEMINFO = """MemTotal:        8000000 kB
MemFree:         1000000 kB
MemAvailable:    4000000 kB
Buffers:          100000 kB
"""


def reading(load_per_cpu=None, mem_available_pct=None):
    return P.Reading(load_per_cpu=load_per_cpu, mem_available_pct=mem_available_pct)


def check_ratio(test, value, want):
    assert value is not None
    test.assertAlmostEqual(value, want)


class Parse(unittest.TestCase):
    def test_load_divides_the_one_minute_average_by_cpu_count(self):
        found = P.read(LOADAVG, MEMINFO, 4)
        check_ratio(self, found.load_per_cpu, 0.2)
        check_ratio(self, found.mem_available_pct, 50.0)

    def test_a_missing_file_reads_as_unknown(self):
        found = P.read(None, MEMINFO, 4)
        self.assertIsNone(found.load_per_cpu)
        check_ratio(self, found.mem_available_pct, 50.0)

    def test_a_missing_meminfo_reads_as_unknown(self):
        found = P.read(LOADAVG, None, 4)
        check_ratio(self, found.load_per_cpu, 0.2)
        self.assertIsNone(found.mem_available_pct)

    def test_garbage_reads_as_unknown_instead_of_raising(self):
        found = P.read("hot garbage\n", "also garbage\n", 4)
        self.assertEqual(found, reading())

    def test_a_missing_cpu_count_leaves_only_load_unknown(self):
        found = P.read(LOADAVG, MEMINFO, None)
        self.assertIsNone(found.load_per_cpu)
        check_ratio(self, found.mem_available_pct, 50.0)

    def test_a_zero_cpu_count_leaves_load_unknown(self):
        found = P.read(LOADAVG, MEMINFO, 0)
        self.assertIsNone(found.load_per_cpu)

    def test_a_meminfo_without_available_reads_as_unknown(self):
        found = P.read(LOADAVG, "MemTotal: 8000000 kB\n", 4)
        self.assertIsNone(found.mem_available_pct)


class GarbageMemTotal(unittest.TestCase):
    """The percent fact shares the resources parser: garbage MemTotal
    reads as unknown everywhere, never as a negative percent."""

    def test_negative_total_reads_unknown_and_never_saturates(self):
        meminfo = "MemTotal: -8000000 kB\nMemAvailable: 4400000 kB\n"
        found = P.read(LOADAVG, meminfo, 4)
        self.assertIsNone(found.mem_available_pct)
        saturated, _detail = P.saturated(found, max_load_per_cpu=2.0, min_mem_available_pct=10.0)
        self.assertFalse(saturated)

    def test_zero_total_reads_unknown(self):
        found = P.read(LOADAVG, "MemTotal: 0 kB\nMemAvailable: 4400000 kB\n", 4)
        self.assertIsNone(found.mem_available_pct)

    def test_fractional_total_parses(self):
        found = P.read(LOADAVG, "MemTotal: 8000000.5 kB\nMemAvailable: 4400000 kB\n", 4)
        check_ratio(self, found.mem_available_pct, 55.0)

    def test_duplicate_total_reads_the_last_line(self):
        good = "MemTotal: 8000000 kB\n"
        bad = "MemTotal: nope kB\n"
        avail = "MemAvailable: 4400000 kB\n"
        found = P.read(LOADAVG, bad + good + avail, 4)
        check_ratio(self, found.mem_available_pct, 55.0)
        found = P.read(LOADAVG, good + bad + avail, 4)
        self.assertIsNone(found.mem_available_pct)

    def test_duplicate_available_reads_the_last_line(self):
        total = "MemTotal: 8000000 kB\n"
        good = "MemAvailable: 4400000 kB\n"
        bad = "MemAvailable: nope kB\n"
        found = P.read(LOADAVG, total + bad + good, 4)
        check_ratio(self, found.mem_available_pct, 55.0)
        found = P.read(LOADAVG, total + good + bad, 4)
        self.assertIsNone(found.mem_available_pct)

    def test_nonfinite_available_reads_unknown_and_never_saturates(self):
        meminfos = [
            "MemTotal: 8000000 kB\nMemAvailable: inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: -inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: nan kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: 1e999 kB\n",
        ]
        for meminfo in meminfos:
            with self.subTest(meminfo=meminfo):
                found = P.read(LOADAVG, meminfo, 4)
                self.assertIsNone(found.mem_available_pct)
                saturated, _detail = P.saturated(
                    found, max_load_per_cpu=2.0, min_mem_available_pct=10.0
                )
                self.assertFalse(saturated)
                snapshot = R.parse_pressure(LOADAVG, meminfo, 4)
                self.assertIsNone(snapshot.mem_available_pct)
                self.assertIsNone(snapshot.mem_total_mb)
                self.assertIsNone(snapshot.mem_available_mb)
                self.assertFalse(snapshot.saturated)

    def test_percent_agrees_with_resources_on_valid_and_garbage_input(self):
        meminfos = [
            MEMINFO,
            "MemTotal: 8000000 kB\n",
            "also garbage\n",
            "MemTotal: nope kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: -8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 0 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000.5 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: -4 kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: -inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: nan kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: 1e999 kB\n",
            "MemTotal: nope kB\nMemTotal: 8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000 kB\nMemTotal: nope kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: 4400000 kB\nMemAvailable: nope kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: nope kB\nMemAvailable: 4400000 kB\n",
        ]
        for meminfo in meminfos:
            with self.subTest(meminfo=meminfo):
                mine = P.read(LOADAVG, meminfo, 4).mem_available_pct
                theirs = R.parse_pressure(LOADAVG, meminfo, 4).mem_available_pct
                self.assertEqual(mine, theirs)


class LoadAgreement(unittest.TestCase):
    """The load-per-CPU fact has one resolver: both entry points divide
    the same loadavg by the same CPU count with the same rounding."""

    def test_nonfinite_loadavg_reads_unknown_and_never_saturates(self):
        loadavgs = [
            "nan 0.60 0.40 1/200 12345\n",
            "inf 0.60 0.40 1/200 12345\n",
            "-inf 0.60 0.40 1/200 12345\n",
            "1e999 0.60 0.40 1/200 12345\n",
        ]
        for loadavg in loadavgs:
            with self.subTest(loadavg=loadavg):
                found = P.read(loadavg, MEMINFO, 4)
                self.assertIsNone(found.load_per_cpu)
                saturated, _detail = P.saturated(
                    found, max_load_per_cpu=2.0, min_mem_available_pct=10.0
                )
                self.assertFalse(saturated)
                snapshot = R.parse_pressure(loadavg, MEMINFO, 4)
                self.assertIsNone(snapshot.load_per_cpu)
                self.assertIsNone(snapshot.load_1min)
                self.assertFalse(snapshot.saturated)

    def test_nonfinite_loadavg_keeps_mem_known(self):
        loadavgs = [
            "nan 0.60 0.40 1/200 12345\n",
            "inf 0.60 0.40 1/200 12345\n",
            "-inf 0.60 0.40 1/200 12345\n",
            "1e999 0.60 0.40 1/200 12345\n",
        ]
        for loadavg in loadavgs:
            with self.subTest(loadavg=loadavg):
                found = P.read(loadavg, MEMINFO, 4)
                check_ratio(self, found.mem_available_pct, 50.0)

    def test_load_per_cpu_agrees_with_resources_on_valid_and_garbage_input(self):
        loadavgs = [
            LOADAVG,
            "8.016 0.10 0.10 1/100 1\n",
            "also garbage\n",
            "",
            None,
            "nan 0.60 0.40 1/200 12345\n",
            "inf 0.60 0.40 1/200 12345\n",
            "-inf 0.60 0.40 1/200 12345\n",
            "1e999 0.60 0.40 1/200 12345\n",
        ]
        for ncpu in (4, 2, 1, 0, None, True):
            for loadavg in loadavgs:
                with self.subTest(loadavg=loadavg, ncpu=ncpu):
                    mine = P.read(loadavg, MEMINFO, ncpu).load_per_cpu
                    theirs = R.parse_pressure(loadavg, MEMINFO, ncpu).load_per_cpu
                    self.assertEqual(mine, theirs)

    def test_rounding_boundary_gives_one_verdict(self):
        loadavg = "8.016 0.10 0.10 1/100 1\n"
        found = P.read(loadavg, MEMINFO, 4)
        snapshot = R.parse_pressure(loadavg, MEMINFO, 4)
        self.assertEqual(found.load_per_cpu, 2.0)
        self.assertEqual(snapshot.load_per_cpu, 2.0)
        launch_hot, _detail = P.saturated(found, max_load_per_cpu=2.0, min_mem_available_pct=10.0)
        self.assertEqual(launch_hot, snapshot.saturated)


class TotalAgreement(unittest.TestCase):
    """The total-MB fact has one resolver: pressure, resources and heavy
    divide the same MemTotal with the same rounding."""

    def test_total_mb_agrees_across_pressure_resources_and_heavy(self):
        from korapy import heavy as H

        meminfos = [
            MEMINFO,
            "MemTotal: 8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000.5 kB\nMemAvailable: 4400000 kB\n",
            "also garbage\n",
            "MemTotal: nope kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: -8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 0 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: inf kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: -inf kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: nan kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 1e999 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000 kB\n",
            "MemTotal: nope kB\nMemTotal: 8000000 kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 8000000 kB\nMemTotal: nope kB\nMemAvailable: 4400000 kB\n",
            None,
        ]
        for meminfo in meminfos:
            with self.subTest(meminfo=meminfo):
                want = P.mem_total_mb(meminfo)
                self.assertEqual(R.mem_total_mb(meminfo), want)
                info = H.host_info(
                    read=lambda path, text=meminfo: text,
                    cpu_count=4,
                    python_version="3.11",
                )
                self.assertEqual(info["mem_mb"], want)

    def test_nonfinite_total_reads_unknown_everywhere(self):
        from korapy import heavy as H

        meminfos = [
            "MemTotal: inf kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: -inf kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: nan kB\nMemAvailable: 4400000 kB\n",
            "MemTotal: 1e999 kB\nMemAvailable: 4400000 kB\n",
        ]
        for meminfo in meminfos:
            with self.subTest(meminfo=meminfo):
                self.assertIsNone(P.mem_total_mb(meminfo))
                self.assertIsNone(R.mem_total_mb(meminfo))
                info = H.host_info(
                    read=lambda path, text=meminfo: text,
                    cpu_count=4,
                    python_version="3.11",
                )
                self.assertIsNone(info["mem_mb"])
                self.assertIsNone(P.read(LOADAVG, meminfo, 4).mem_available_pct)
                self.assertIsNone(R.parse_pressure(LOADAVG, meminfo, 4).mem_total_mb)

    def test_nonfinite_available_keeps_total_known(self):
        from korapy import heavy as H

        meminfos = [
            "MemTotal: 8000000 kB\nMemAvailable: inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: -inf kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: nan kB\n",
            "MemTotal: 8000000 kB\nMemAvailable: 1e999 kB\n",
        ]
        for meminfo in meminfos:
            with self.subTest(meminfo=meminfo):
                self.assertEqual(P.mem_total_mb(meminfo), 7812.5)
                self.assertEqual(R.mem_total_mb(meminfo), 7812.5)
                info = H.host_info(
                    read=lambda path, text=meminfo: text,
                    cpu_count=4,
                    python_version="3.11",
                )
                self.assertEqual(info["mem_mb"], 7812.5)

    def test_snapshot_total_reuses_the_shared_resolver(self):
        meminfo = "MemTotal: 8000000 kB\nMemAvailable: 4400000 kB\n"
        snapshot = R.parse_pressure(LOADAVG, meminfo, 4)
        self.assertEqual(snapshot.mem_total_mb, P.mem_total_mb(meminfo))
        self.assertEqual(snapshot.mem_total_mb, R.mem_total_mb(meminfo))


class Saturate(unittest.TestCase):
    def test_a_quiet_host_is_not_saturated(self):
        saturated, _detail = P.saturated(
            reading(0.2, 50.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertFalse(saturated)

    def test_load_above_max_saturates_and_names_load(self):
        saturated, detail = P.saturated(
            reading(8.0, 50.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertTrue(saturated)
        self.assertIn("load", detail)
        self.assertIn("8", detail)

    def test_low_available_memory_saturates_and_names_memory(self):
        saturated, detail = P.saturated(
            reading(0.2, 3.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertTrue(saturated)
        self.assertIn("MemAvailable", detail)
        self.assertIn("3", detail)

    def test_both_over_the_line_names_both(self):
        saturated, detail = P.saturated(
            reading(8.0, 3.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertTrue(saturated)
        self.assertIn("load", detail)
        self.assertIn("MemAvailable", detail)

    def test_exactly_at_the_line_is_not_saturated(self):
        saturated, _detail = P.saturated(
            reading(2.0, 10.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertFalse(saturated)

    def test_a_ratio_that_rounds_onto_the_line_is_not_saturated(self):
        meminfo = "MemTotal: 10000 kB\nMemAvailable: 996 kB\n"
        found = P.read(LOADAVG, meminfo, 4)
        self.assertEqual(found.mem_available_pct, 10.0)
        self.assertEqual(
            found.mem_available_pct,
            R.parse_pressure(LOADAVG, meminfo, 4).mem_available_pct,
        )
        saturated, _detail = P.saturated(found, max_load_per_cpu=2.0, min_mem_available_pct=10.0)
        self.assertFalse(saturated)

    def test_unknown_never_saturates(self):
        saturated, _detail = P.saturated(
            reading(), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertFalse(saturated)

    def test_half_unknown_still_decides_on_the_known_half(self):
        saturated, _detail = P.saturated(
            reading(None, 3.0), max_load_per_cpu=2.0, min_mem_available_pct=10.0
        )
        self.assertTrue(saturated)


def seams(files, ncpu=4):
    def read_text(path):
        if path not in files:
            raise OSError(f"no such file: {path}")
        return files[path]

    return (
        mock.patch.object(P, "_read_text", read_text),
        mock.patch.object(P, "_cpu_count", lambda: ncpu),
    )


class ProductionRead(unittest.TestCase):
    def test_production_reads_through_the_seams(self):
        files = {"/proc/loadavg": LOADAVG, "/proc/meminfo": MEMINFO}
        for patcher in seams(files):
            self.enterContext(patcher)
        found = P.production_read()
        check_ratio(self, found.load_per_cpu, 0.2)
        check_ratio(self, found.mem_available_pct, 50.0)

    def test_unreadable_files_read_as_unknown_instead_of_raising(self):
        for patcher in seams({}):
            self.enterContext(patcher)
        self.assertEqual(P.production_read(), reading())

    def test_a_missing_cpu_count_reads_load_as_unknown(self):
        files = {"/proc/loadavg": LOADAVG, "/proc/meminfo": MEMINFO}
        for patcher in seams(files, ncpu=None):
            self.enterContext(patcher)
        found = P.production_read()
        self.assertIsNone(found.load_per_cpu)
        check_ratio(self, found.mem_available_pct, 50.0)
