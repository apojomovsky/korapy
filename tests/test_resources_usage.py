"""The measured usage report: configured prices against per-unit accounting.

Pure checks over `resourcedoctor` loaders and the `resources-usage` row,
with fakes at the manager seams: no systemd, no registry, no disk.
"""

import unittest
from types import SimpleNamespace

from tests.test_resources_doctor import by_name, readings
from korapy import resourcedoctor
from korapy import resources as R

NOW = 1_000_000.0

WORKER = {"cpu_m": 1000, "memory_mb": 2048, "pids": 100}


def show(cpu_nsec="3600000000000", memory="2147483648", peak="4294967296", tasks="50"):
    return (
        f"CPUUsageNSec={cpu_nsec}\n"
        f"MemoryCurrent={memory}\n"
        f"MemoryPeak={peak}\n"
        f"TasksCurrent={tasks}\n"
        "ActiveState=active\n"
        "FragmentPath=/run/systemd/transient/korapy-agent-web-3.service\n"
    )


def dump(text, code=0):
    return SimpleNamespace(returncode=code, stdout=text, stderr="")


class LoadUnitAccounting(unittest.TestCase):
    def test_dumps_parse_per_unit(self):
        seen = []

        def run(argv):
            seen.append(argv)
            return dump(show())

        actual = resourcedoctor.load_unit_accounting(["korapy-agent-web-3"], run=run)
        self.assertEqual(seen, [["systemctl", "--user", "show", "korapy-agent-web-3"]])
        self.assertIsNotNone(actual)
        assert actual is not None
        self.assertEqual(actual["korapy-agent-web-3"]["CPUUsageNSec"], "3600000000000")

    def test_a_failed_unit_skips_while_others_parse(self):
        def run(argv):
            if argv[-1] == "gone":
                return dump("", code=1)
            return dump(show())

        actual = resourcedoctor.load_unit_accounting(["gone", "korapy-agent-web-3"], run=run)
        self.assertIsNotNone(actual)
        assert actual is not None
        self.assertEqual(list(actual), ["korapy-agent-web-3"])

    def test_a_raising_unit_skips_while_others_parse(self):
        def run(argv):
            if argv[-1] == "burst":
                raise OSError("bus hiccup")
            return dump(show())

        actual = resourcedoctor.load_unit_accounting(
            ["korapy-agent-web-3", "burst", "korapy-agent-web-4"], run=run
        )
        self.assertIsNotNone(actual)
        assert actual is not None
        self.assertEqual(sorted(actual), ["korapy-agent-web-3", "korapy-agent-web-4"])

    def test_no_successful_dump_reads_as_unreadable(self):
        def run(argv):
            raise OSError("no bus")

        self.assertIsNone(resourcedoctor.load_unit_accounting(["korapy-agent-web-3"], run=run))

        def failing(argv):
            return dump("", code=1)

        self.assertIsNone(resourcedoctor.load_unit_accounting(["korapy-agent-web-3"], run=failing))


class UnitSample(unittest.TestCase):
    def props(self, **over):
        text = show(**over)
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def test_a_rate_divides_the_counter_by_the_age(self):
        sample = resourcedoctor.unit_sample(
            "korapy-agent-web-3",
            self.props(),
            role="worker",
            started_at=NOW - 3600.0,
            now=NOW,
        )
        self.assertIsNotNone(sample)
        assert sample is not None
        # 3.6e12 nsec over one hour: one core, 1000 millicores.
        self.assertAlmostEqual(sample.cpu_m, 1000.0, places=1)
        self.assertEqual(sample.memory_mb, 2048.0)
        self.assertEqual(sample.memory_peak_mb, 4096.0)

    def test_memory_readings_are_optional_but_cpu_is_not(self):
        sample = resourcedoctor.unit_sample(
            "u",
            {"CPUUsageNSec": "1000000000"},
            role="worker",
            started_at=NOW - 100.0,
            now=NOW,
        )
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertIsNone(sample.memory_mb)
        missing = resourcedoctor.unit_sample(
            "u", {}, role="worker", started_at=NOW - 100.0, now=NOW
        )
        self.assertIsNone(missing)

    def test_unset_counters_and_unknown_roles_are_excluded(self):
        full = str((1 << 64) - 1)
        for props in (
            {"CPUUsageNSec": full},
            {"CPUUsageNSec": "nope"},
            {"CPUUsageNSec": "-3"},
        ):
            self.assertIsNone(
                resourcedoctor.unit_sample(
                    "u", props, role="worker", started_at=NOW - 100.0, now=NOW
                )
            )
        self.assertIsNone(
            resourcedoctor.unit_sample(
                "u",
                self.props(),
                role="bogus",
                started_at=NOW - 100.0,
                now=NOW,
            )
        )

    def test_a_missing_or_stale_start_is_excluded_never_zero(self):
        props = self.props()
        for started_at in (None, True, "yesterday", NOW + 10.0, NOW - 90000.0):
            self.assertIsNone(
                resourcedoctor.unit_sample(
                    "u", props, role="worker", started_at=started_at, now=NOW
                )
            )


class SummarizeUsage(unittest.TestCase):
    def test_per_role_average_and_peak_against_the_price(self):
        samples = (
            resourcedoctor.UnitSample("a", "worker", 3600.0, 100.0, 512.0, 900.0),
            resourcedoctor.UnitSample("b", "worker", 3600.0, 300.0, 1536.0, 1900.0),
        )
        rows = resourcedoctor.summarize_usage(samples, {"worker": dict(WORKER)})
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row.role, row.units, row.defaulted), ("worker", 2, False))
        self.assertEqual(row.price, R.Usage(1000, 2048, 100))
        self.assertEqual((row.avg_cpu_m, row.peak_cpu_m), (200.0, 300.0))
        self.assertEqual((row.avg_memory_mb, row.peak_memory_mb), (1024.0, 1900.0))

    def test_an_unpriced_role_compares_against_its_default_marked(self):
        samples = (resourcedoctor.UnitSample("a", "triage", 60.0, 50.0, None, None),)
        rows = resourcedoctor.summarize_usage(samples, {})
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0].defaulted)
        self.assertEqual(rows[0].price, R.DEFAULT_ROLE_CHARGES["triage"])
        self.assertIsNone(rows[0].avg_memory_mb)
        self.assertIsNone(rows[0].peak_memory_mb)

    def test_roles_without_samples_stay_out(self):
        self.assertEqual(resourcedoctor.summarize_usage((), {"worker": dict(WORKER)}), ())


class LoadUnitSamples(unittest.TestCase):
    def test_samples_resolve_roles_and_starts_through_the_registry(self):
        entries = {
            "korapy-agent-web-3": {
                "id": "korapy-agent-web-3",
                "role": "worker",
                "started_at": NOW - 3600.0,
            }
        }

        def list_fn(prefix):
            return [("korapy-agent-web-3", "active", "")]

        def run(argv):
            return dump(show())

        loaded = resourcedoctor.load_unit_samples(
            ("korapy-agent-",), entries, list_fn=list_fn, run=run, now=NOW
        )
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.excluded, 0)
        self.assertEqual(len(loaded.samples), 1)
        self.assertEqual(loaded.samples[0].role, "worker")

    def test_unregistered_and_stale_units_count_as_excluded(self):
        entries = {
            "korapy-agent-web-4": {
                "id": "korapy-agent-web-4",
                "role": "worker",
                "started_at": NOW - 90000.0,
            }
        }

        def list_fn(prefix):
            return [
                ("korapy-agent-web-3", "active", ""),
                ("korapy-agent-web-4", "active", ""),
                ("korapy-agent-web-5", "failed", ""),
            ]

        def run(argv):
            return dump(show())

        loaded = resourcedoctor.load_unit_samples(
            ("korapy-agent-",), entries, list_fn=list_fn, run=run, now=NOW
        )
        self.assertIsNotNone(loaded)
        assert loaded is not None
        # web-3 never registered (no started_at), web-4 started outside
        # the window, web-5 is not live: no samples, two excluded.
        self.assertEqual(loaded.samples, ())
        self.assertEqual(loaded.excluded, 2)

    def test_a_raising_dump_still_samples_the_other_units(self):
        entries = {
            "korapy-agent-web-3": {
                "id": "korapy-agent-web-3",
                "role": "worker",
                "started_at": NOW - 3600.0,
            },
            "korapy-agent-web-4": {
                "id": "korapy-agent-web-4",
                "role": "worker",
                "started_at": NOW - 3600.0,
            },
        }

        def list_fn(prefix):
            return [("korapy-agent-web-3", "active", ""), ("korapy-agent-web-4", "active", "")]

        def run(argv):
            if argv[-1] == "korapy-agent-web-4":
                raise OSError("bus hiccup")
            return dump(show())

        loaded = resourcedoctor.load_unit_samples(
            ("korapy-agent-",), entries, list_fn=list_fn, run=run, now=NOW
        )
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(len(loaded.samples), 1)
        self.assertEqual(loaded.samples[0].unit, "korapy-agent-web-3")
        self.assertEqual(loaded.excluded, 1)

    def test_an_unreachable_manager_reads_as_unreadable(self):
        def list_fn(prefix):
            from korapy import units

            raise units.Unreachable("no bus")

        loaded = resourcedoctor.load_unit_samples(
            ("korapy-agent-",), {}, list_fn=list_fn, run=lambda argv: None, now=NOW
        )
        self.assertIsNone(loaded)

    def test_a_reachable_prefix_still_samples_when_another_is_down(self):
        from korapy import units

        entries = {
            "other-web-3": {
                "id": "other-web-3",
                "role": "worker",
                "started_at": NOW - 3600.0,
            }
        }

        def list_fn(prefix):
            if prefix == "korapy-agent-":
                raise units.Unreachable("no bus")
            return [("other-web-3", "active", "")]

        def run(argv):
            return dump(show())

        loaded = resourcedoctor.load_unit_samples(
            ("korapy-agent-", "other-"),
            entries,
            list_fn=list_fn,
            run=run,
            now=NOW,
        )
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(len(loaded.samples), 1)
        self.assertEqual(loaded.samples[0].unit, "other-web-3")
        self.assertEqual(loaded.excluded, 0)


class UsageRow(unittest.TestCase):
    def test_prices_compare_against_measured_use(self):
        samples = (resourcedoctor.UnitSample("a", "worker", 3600.0, 120.5, 900.0, 1900.0),)
        rows = by_name(
            resourcedoctor.check(
                readings(
                    role_charges={"worker": dict(WORKER)},
                    unit_samples=samples,
                )
            )
        )
        self.assertEqual(rows["resources-usage"].status, "ok")
        detail = rows["resources-usage"].detail
        self.assertIn("worker: price 1000 cpu_m/2048 MB", detail)
        self.assertIn("1 unit", detail)
        self.assertIn("120.5", detail)

    def test_a_default_price_is_marked_and_excluded_units_counted(self):
        samples = (resourcedoctor.UnitSample("a", "triage", 60.0, 50.0, None, None),)
        rows = by_name(
            resourcedoctor.check(readings(role_charges={}, unit_samples=samples, units_excluded=2))
        )
        detail = rows["resources-usage"].detail
        self.assertIn("(default)", detail)
        self.assertIn("2 units", detail)

    def test_no_samples_stays_ok(self):
        rows = by_name(resourcedoctor.check(readings()))
        self.assertEqual(rows["resources-usage"].status, "ok")
        self.assertIn("no agent units", rows["resources-usage"].detail)

    def test_unreadable_accounting_warns(self):
        rows = by_name(resourcedoctor.check(readings(unit_samples=None)))
        self.assertEqual(rows["resources-usage"].status, "warn")
        self.assertIn("unreadable", rows["resources-usage"].detail)
        self.assertIn("`korapy doctor` again", rows["resources-usage"].fix)


if __name__ == "__main__":
    unittest.main()
