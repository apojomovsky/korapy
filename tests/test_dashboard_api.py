"""The dashboard API state: the doctor row and the loop's outage alert.

Everything runs against fakes at the seams: a fake probe and clock for
the pure core, temporary files for the loop state, and a recording
`send` for the alert. No socket, no systemd, no real state dir.
"""

import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from korapy import dashboardapi, doctor, drive, paths


def proc(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def show_output(load="loaded", active="active", sub="running"):
    return f"LoadState={load}\nActiveState={active}\nSubState={sub}\n"


def ok_probe(payload=None):
    def fetch(addr, timeout):
        return {"snapshot_build_s": 0.5, "snapshot_age_s": 10} if payload is None else payload

    return fetch


def refused_probe():
    def fetch(addr, timeout):
        raise ConnectionRefusedError(111, "Connection refused")

    return fetch


def timeout_probe():
    def fetch(addr, timeout):
        raise TimeoutError("timed out")

    return fetch


def wrong_probe():
    def fetch(addr, timeout):
        raise ValueError("serve health answered HTTP 500")

    return fetch


def unit_state(active="active", sub="running", load="loaded"):
    return f"{active} ({sub})" if load == "loaded" else "not installed"


class CheckDashboardApiTest(unittest.TestCase):
    def test_no_reading_is_no_row(self):
        self.assertEqual(doctor.check_dashboard_api(None), [])

    def test_ok_is_an_ok_row(self):
        view = doctor.DashboardApi(
            status="ok", addr="127.0.0.1:8420", detail="answers", unit="active (running)"
        )
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual((row.name, row.status), ("dashboard-api", "ok"))
        self.assertIn("127.0.0.1:8420", row.detail)

    def test_down_is_a_failing_row(self):
        view = doctor.DashboardApi(
            status="down", addr="127.0.0.1:8420", detail="refused", unit="inactive (dead)"
        )
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual((row.name, row.status), ("dashboard-api", "fail"))
        self.assertIn("korapy serve", row.fix)

    def test_not_installed_is_an_ok_row(self):
        view = doctor.DashboardApi(
            status="not-installed", addr="", detail="nothing", unit="not installed"
        )
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual((row.name, row.status), ("dashboard-api", "ok"))

    def test_exception_is_a_failing_row(self):
        (row,) = doctor.check_dashboard_api(ValueError("boom"))
        self.assertEqual((row.name, row.status), ("dashboard-api", "fail"))

    def test_down_exits_with_the_gate_said_no_code(self):
        view = doctor.DashboardApi(status="down", addr="a", detail="d", unit="u")
        self.assertEqual(doctor.exit_code(doctor.check_dashboard_api(view)), 1)

    def test_json_carries_the_row(self):
        view = doctor.DashboardApi(status="down", addr="a", detail="d", unit="u")
        document = json.loads(doctor.render(doctor.check_dashboard_api(view), json_mode=True))
        self.assertEqual(document["schema_version"], doctor.SCHEMA_VERSION)
        self.assertEqual(document["checks"][0]["name"], "dashboard-api")


class LoadViewTest(unittest.TestCase):
    def test_no_settings_is_no_reading(self):
        self.assertIsNone(doctor.load_dashboard_api_view(None, unit="u", has_client=False))

    def test_no_unit_and_no_client_is_not_installed_without_probing(self):
        calls = []

        def fetch(addr, timeout):
            calls.append(addr)
            return {}

        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="not installed", has_client=False, fetch=fetch
        )
        self.assertEqual(view.status, "not-installed")
        self.assertEqual(calls, [])

    def test_client_copy_probes_even_without_a_unit(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="not installed", has_client=True, fetch=ok_probe()
        )
        self.assertEqual(view.status, "ok")

    def test_refused_probe_is_down(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="active (running)", has_client=False, fetch=refused_probe()
        )
        self.assertEqual(view.status, "down")
        self.assertIn("refused", view.detail.lower())

    def test_timeout_probe_is_down(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="active (running)", has_client=False, fetch=timeout_probe()
        )
        self.assertEqual(view.status, "down")

    def test_wrong_answer_is_down(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="active (running)", has_client=False, fetch=wrong_probe()
        )
        self.assertEqual(view.status, "down")
        self.assertIn("500", view.detail)

    def test_unreachable_manager_with_refused_probe_is_down(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        calls = []

        def fetch(addr, timeout):
            calls.append(addr)
            raise ConnectionRefusedError(111, "Connection refused")

        view = doctor.load_dashboard_api_view(
            resolved, unit="unreachable: no bus", has_client=False, fetch=fetch
        )
        self.assertEqual(view.status, "down")
        self.assertEqual(calls, [("127.0.0.1", 8420)])
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual(row.status, "fail")

    def test_unreachable_manager_with_answering_probe_is_ok(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="unreachable: no bus", has_client=False, fetch=ok_probe()
        )
        self.assertEqual(view.status, "ok")

    def test_bad_bind_or_port_is_no_reading(self):
        bad = [
            {"serve.bind": "127.0.0.1", "serve.port": 0},
            {"serve.bind": "127.0.0.1", "serve.port": 65536},
            {"serve.bind": "127.0.0.1", "serve.port": True},
            {"serve.bind": "127.0.0.1", "serve.port": "8420"},
            {"serve.bind": "", "serve.port": 8420},
            {"serve.bind": None, "serve.port": 8420},
            {"serve.port": 8420},
            {"serve.bind": "127.0.0.1"},
        ]
        for resolved in bad:
            with self.subTest(resolved=resolved):
                self.assertIsNone(
                    doctor.load_dashboard_api_view(
                        resolved,
                        unit="active (running)",
                        has_client=True,
                        fetch=ok_probe(),
                    )
                )


class IsInstalledTest(unittest.TestCase):
    def test_unreachable_manager_still_needs_a_probe(self):
        self.assertTrue(dashboardapi.is_installed("unreachable: no bus", False))

    def test_unknown_unit_still_needs_a_probe(self):
        self.assertTrue(dashboardapi.is_installed("unknown", False))
        self.assertTrue(dashboardapi.is_installed("unknown (unknown)", False))

    def test_not_installed_without_a_client_needs_no_probe(self):
        self.assertFalse(dashboardapi.is_installed("not installed", False))

    def test_client_copy_needs_a_probe_without_a_unit(self):
        self.assertTrue(dashboardapi.is_installed("not installed", True))

    def test_known_unit_needs_a_probe(self):
        self.assertTrue(dashboardapi.is_installed("active (running)", False))
        self.assertTrue(dashboardapi.is_installed("inactive (dead)", False))

    def test_non_string_unit_needs_no_probe(self):
        self.assertFalse(dashboardapi.is_installed(None, False))


class UnreachableManagerDecisionTest(unittest.TestCase):
    """Ticket 2176: an unreachable manager is unknown, never not-installed.

    The decided behavior is probe-anyway behind the existing seams: the
    loopback port is probed, a refused probe reads down (the doctor row
    fails with exit 1 and the loop keeps the outage clock instead of
    silently clearing it), and an answering probe reads ok. The
    user-manager row already owns the bus failure, so this watch reports
    probe truth only.
    """

    def test_unreachable_refused_probe_chain_fails_with_exit_1(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="unreachable: no bus", has_client=False, fetch=refused_probe()
        )
        self.assertEqual(view.status, "down")
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual((row.name, row.status), ("dashboard-api", "fail"))
        self.assertEqual(doctor.exit_code([row]), 1)

    def test_unreachable_answering_probe_chain_is_ok(self):
        resolved = {"serve.bind": "127.0.0.1", "serve.port": 8420}
        view = doctor.load_dashboard_api_view(
            resolved, unit="unreachable: no bus", has_client=False, fetch=ok_probe()
        )
        self.assertEqual(view.status, "ok")
        (row,) = doctor.check_dashboard_api(view)
        self.assertEqual((row.name, row.status), ("dashboard-api", "ok"))
        self.assertEqual(doctor.exit_code([row]), 0)

    def test_unreachable_manager_with_refused_probe_keeps_the_outage_clock(self):
        with tempfile.TemporaryDirectory(prefix="korapy-api-2176-") as tmp:
            state = os.path.join(tmp, "dashboard-api.json")
            with open(state, "w", encoding="utf-8") as handle:
                handle.write('{"down_since": 1000.0, "alerted": false}')

            def run(argv):
                raise OSError("no bus")

            installed = dashboardapi.production_installed(
                run=run, env={"KORAPY_CACHE": os.path.join(tmp, "nowhere")}
            )
            self.assertTrue(installed)
            err, sent = io.StringIO(), []
            drive._record_dashboard_api(
                addr=("127.0.0.1", 8420),
                installed=installed,
                probe=refused_probe(),
                state_path=state,
                alert_after_s=300,
                send=sent.append,
                err=err,
                now=1100.0,
            )
            out = err.getvalue()
            self.assertIn("dashboard api down", out)
            self.assertNotIn("not installed", out)
            kept = dashboardapi.load_state(state)
            self.assertEqual((kept["down_since"], kept["alerted"]), (1000.0, False))
            self.assertEqual(sent, [])


class ProbeHealthTest(unittest.TestCase):
    def test_ipv6_probe_connects_with_the_bare_host(self):
        seen = {}

        class FakeResp:
            status = 200

            def read(self, size):
                return b"{}"

        class FakeConn:
            def __init__(self, host, port, timeout=None):
                seen["host"] = host

            def request(self, *args, **kwargs):
                pass

            def getresponse(self):
                return FakeResp()

            def close(self):
                pass

        with mock.patch("http.client.HTTPConnection", FakeConn):
            payload = dashboardapi.probe_health(("::1", 8420), 2.0)
        self.assertEqual(payload, {})
        self.assertEqual(seen["host"], "::1")


class LoadUnitTest(unittest.TestCase):
    def test_active_unit_reads_its_state(self):
        run = lambda argv: proc(show_output())
        self.assertEqual(doctor.load_dashboard_api_unit(run=run), "active (running)")

    def test_missing_unit_reads_not_installed(self):
        run = lambda argv: proc(show_output(load="not-found", active="inactive", sub="dead"))
        self.assertEqual(doctor.load_dashboard_api_unit(run=run), "not installed")

    def test_unreachable_manager_reads_unreachable(self):
        def run(argv):
            raise OSError("no bus")

        self.assertTrue(doctor.load_dashboard_api_unit(run=run).startswith("unreachable:"))

    def test_failing_query_reads_unreachable(self):
        run = lambda argv: proc("", returncode=1)
        self.assertTrue(doctor.load_dashboard_api_unit(run=run).startswith("unreachable:"))

    def test_failing_query_keeps_its_detail(self):
        run = lambda argv: SimpleNamespace(returncode=1, stdout="", stderr="nope")
        self.assertIn("nope", doctor.load_dashboard_api_unit(run=run))


class HasClientCopyTest(unittest.TestCase):
    def test_missing_dir_is_no_client(self):
        with tempfile.TemporaryDirectory(prefix="korapy-api-cache-") as cache:
            env = {"KORAPY_CACHE": os.path.join(cache, "nowhere")}
            self.assertFalse(doctor.dashboard_api_has_client(env=env))

    def test_snapshot_file_is_a_client(self):
        with tempfile.TemporaryDirectory(prefix="korapy-api-cache-") as cache:
            env = {"KORAPY_CACHE": cache}
            target = os.path.join(cache, "tui")
            os.makedirs(target)
            with open(os.path.join(target, "snapshot-127.0.0.1_8420.json"), "w") as handle:
                handle.write("{}")
            self.assertTrue(doctor.dashboard_api_has_client(env=env))

    def test_unrelated_files_are_no_client(self):
        with tempfile.TemporaryDirectory(prefix="korapy-api-cache-") as cache:
            env = {"KORAPY_CACHE": cache}
            target = os.path.join(cache, "tui")
            os.makedirs(target)
            with open(os.path.join(target, "notes.txt"), "w") as handle:
                handle.write("hi")
            self.assertFalse(doctor.dashboard_api_has_client(env=env))

    def test_unreadable_dir_reads_as_a_client(self):
        with tempfile.TemporaryDirectory(prefix="korapy-api-cache-") as cache:
            env = {"KORAPY_CACHE": cache}
            with mock.patch.object(os, "listdir", side_effect=PermissionError("denied")):
                self.assertTrue(doctor.dashboard_api_has_client(env=env))

    def test_unresolvable_cache_reads_as_no_client(self):
        with mock.patch.object(paths, "tui_saved_copy_dir", side_effect=paths.PathError("nope")):
            self.assertFalse(doctor.dashboard_api_has_client(env={}))


class FormatTest(unittest.TestCase):
    def test_span_pins_units(self):
        self.assertEqual(dashboardapi.format_span(45), "45s")
        self.assertEqual(dashboardapi.format_span(360), "6m")
        self.assertEqual(dashboardapi.format_span(7200), "2h")
        self.assertEqual(dashboardapi.format_span(3 * 86400), "3d")

    def test_span_unknown_on_bad_input(self):
        self.assertEqual(dashboardapi.format_span(None), "unknown")
        self.assertEqual(dashboardapi.format_span("soon"), "unknown")

    def test_addr_brackets_ipv6(self):
        self.assertEqual(dashboardapi.format_addr("::1", 8420), "[::1]:8420")
        self.assertEqual(dashboardapi.format_addr("127.0.0.1", 8420), "127.0.0.1:8420")

    def test_addr_keeps_existing_brackets_single(self):
        self.assertEqual(dashboardapi.format_addr("[::1]", 8420), "[::1]:8420")


class LoadStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-api-load-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "dashboard-api.json")

    def test_missing_state_reads_clear(self):
        self.assertIsNone(dashboardapi.load_state(os.path.join(self.tmp.name, "missing.json")))

    def test_empty_state_reads_clear(self):
        with open(self.state, "w") as handle:
            handle.write("\n")
        self.assertIsNone(dashboardapi.load_state(self.state))

    def test_corrupt_state_raises(self):
        with open(self.state, "w") as handle:
            handle.write("{oops")
        with self.assertRaises(dashboardapi.DashboardApiError):
            dashboardapi.load_state(self.state)

    def test_non_dict_state_raises(self):
        with open(self.state, "w") as handle:
            handle.write("[1]\n")
        with self.assertRaises(dashboardapi.DashboardApiError):
            dashboardapi.load_state(self.state)

    def test_unreadable_state_raises(self):
        with self.assertRaises(dashboardapi.DashboardApiError):
            dashboardapi.load_state(self.tmp.name)


class UpdateTest(unittest.TestCase):
    def test_up_stays_clear(self):
        self.assertEqual(
            dashboardapi.update(None, status="up", at=1000.0, alert_after_s=300), (None, None)
        )

    def test_not_installed_stays_clear(self):
        self.assertEqual(
            dashboardapi.update(None, status="not-installed", at=1000.0, alert_after_s=300),
            (None, None),
        )

    def test_first_down_opens_quietly(self):
        state, event = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        self.assertEqual((state["down_since"], state["alerted"], event), (1000.0, False, None))

    def test_down_past_the_bound_alerts_once(self):
        state, _ = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        state, event = dashboardapi.update(state, status="down", at=1300.0 + 1.0, alert_after_s=300)
        self.assertEqual(event, "alert")
        self.assertTrue(state["alerted"])
        self.assertIn("ALERT", dashboardapi.render_alert("reason", 301.0))

    def test_further_down_never_alerts_again(self):
        state, _ = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        state, _ = dashboardapi.update(state, status="down", at=1400.0, alert_after_s=300)
        state, event = dashboardapi.update(state, status="down", at=2000.0, alert_after_s=300)
        self.assertEqual(event, None)

    def test_up_after_down_recovers(self):
        state, _ = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        state, _ = dashboardapi.update(state, status="down", at=1400.0, alert_after_s=300)
        fresh, event = dashboardapi.update(state, status="up", at=1500.0, alert_after_s=300)
        self.assertEqual((fresh, event), (None, "recovered"))
        self.assertIn("recovered", dashboardapi.render_recovery(500.0))

    def test_up_without_an_outage_is_quiet(self):
        state, _ = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        fresh, event = dashboardapi.update(state, status="up", at=1100.0, alert_after_s=300)
        self.assertEqual((fresh, event), (None, None))

    def test_flapping_reopens_the_window(self):
        state, _ = dashboardapi.update(None, status="down", at=1000.0, alert_after_s=300)
        state, _ = dashboardapi.update(state, status="up", at=1100.0, alert_after_s=300)
        state, event = dashboardapi.update(state, status="down", at=1200.0, alert_after_s=300)
        self.assertEqual(event, None)
        _, event = dashboardapi.update(state, status="down", at=1600.0, alert_after_s=300)
        self.assertEqual(event, "alert")

    def test_threshold_resolves(self):
        self.assertEqual(dashboardapi.resolve_alert_after_s(None), 300)
        self.assertEqual(dashboardapi.resolve_alert_after_s(60), 60)
        with self.assertRaises(ValueError):
            dashboardapi.resolve_alert_after_s(0)


class RecordOutageTest(unittest.TestCase):
    """Up, down for six minutes, up: one alert and one recovery line."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-api-state-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "dashboard-api.json")
        self.sent = []

    def record(self, status, at, probe):
        err = io.StringIO()
        drive._record_dashboard_api(
            addr=("127.0.0.1", 8420),
            installed=True,
            probe=probe,
            state_path=self.state,
            alert_after_s=300,
            send=lambda text, key=None: self.sent.append(text),
            err=err,
            now=at,
        )
        return err.getvalue()

    def test_outage_sequence_alerts_once_then_recovers(self):
        up = self.record("up", 1000.0, ok_probe())
        self.assertIn("dashboard api ok", up)
        self.assertEqual(self.sent, [])

        down = self.record("down", 1100.0, refused_probe())
        self.assertIn("dashboard api down", down)
        self.assertEqual(self.sent, [])

        late = self.record("down", 1461.0, refused_probe())
        self.assertIn("dashboard api down", late)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ALERT", self.sent[0])

        still = self.record("down", 2000.0, refused_probe())
        self.assertIn("dashboard api down", still)
        self.assertEqual(len(self.sent), 1)

        recovered = self.record("up", 2100.0, ok_probe())
        self.assertIn("dashboard api ok", recovered)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("recovered", self.sent[1].lower())

    def test_not_installed_names_the_state_and_clears(self):
        self.record("down", 1000.0, refused_probe())
        err = io.StringIO()
        drive._record_dashboard_api(
            addr=("127.0.0.1", 8420),
            installed=False,
            probe=refused_probe(),
            state_path=self.state,
            alert_after_s=300,
            send=lambda text, key=None: self.sent.append(text),
            err=err,
            now=1100.0,
        )
        self.assertIn("not installed", err.getvalue())
        self.assertEqual(self.sent, [])
        self.assertFalse(os.path.exists(self.state))

    def test_unwired_pass_stays_silent(self):
        err = io.StringIO()
        drive._record_dashboard_api(
            addr=None,
            installed=None,
            probe=refused_probe(),
            state_path=None,
            alert_after_s=None,
            send=lambda text, key=None: self.sent.append(text),
            err=err,
            now=1000.0,
        )
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(self.sent, [])


class RunPassWiringTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-api-pass-")
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "board.sqlite")
        self.lock = os.path.join(self.tmp.name, "drive.lock")
        self.state = os.path.join(self.tmp.name, "dashboard-api.json")

    def test_non_plan_pass_names_the_api_state(self):
        from korapy import board as store_mod

        store = store_mod.open_store(self.db)
        self.addCleanup(store.close)
        out, err = io.StringIO(), io.StringIO()
        code = drive.run_pass(
            plan=False,
            store=store,
            lock_path=self.lock,
            out=out,
            err=err,
            now=2000.0,
            projects_fn=lambda: [],
            live=frozenset(),
            limits=None,
            quotas={},
            ledger={},
            read_labels=lambda kind, repo, number: [],
            hold_label="hold",
            present_agents=frozenset(),
            live_units=frozenset(),
            gone_s=3600.0,
            driven={},
            dashboard_api_addr=("127.0.0.1", 8420),
            dashboard_api_installed=True,
            dashboard_api_probe=ok_probe(),
            dashboard_api_state_path=self.state,
            dashboard_api_alert_after_s=300,
        )
        self.assertEqual(code, 0)
        self.assertIn("dashboard api ok", err.getvalue())


class RecordOutageFailureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="korapy-api-fail-")
        self.addCleanup(self.tmp.cleanup)
        self.state = os.path.join(self.tmp.name, "dashboard-api.json")
        self.sent = []

    def record(self, installed, probe, now):
        err = io.StringIO()
        drive._record_dashboard_api(
            addr=("127.0.0.1", 8420),
            installed=installed,
            probe=probe,
            state_path=self.state,
            alert_after_s=300,
            send=self.sent.append,
            err=err,
            now=now,
        )
        return err.getvalue()

    def test_corrupt_state_warns_and_restarts_the_window(self):
        with open(self.state, "w") as handle:
            handle.write("{oops")
        out = self.record(True, refused_probe(), 1000.0)
        self.assertIn("cannot record dashboard api state", out)
        self.assertIn("dashboard api down", out)
        self.assertEqual(self.sent, [])
        state = dashboardapi.load_state(self.state)
        self.assertEqual((state["down_since"], state["alerted"]), (1000.0, False))

    def test_clear_failure_warns(self):
        with mock.patch.object(dashboardapi, "clear_state", side_effect=OSError("denied")):
            out = self.record(False, refused_probe(), 1000.0)
        self.assertIn("not installed", out)
        self.assertIn("cannot record dashboard api state", out)

    def test_save_failure_warns_but_still_alerts(self):
        self.record(True, refused_probe(), 1000.0)
        with mock.patch.object(dashboardapi, "save_state", side_effect=OSError("disk full")):
            out = self.record(True, refused_probe(), 1400.0)
        self.assertIn("cannot record dashboard api state", out)
        self.assertEqual(len(self.sent), 1)
        self.assertIn("ALERT", self.sent[0])


class ProductionInstalledTest(unittest.TestCase):
    def test_unreachable_manager_with_no_client_still_installs_the_probe(self):
        def run(argv):
            raise OSError("no bus")

        with tempfile.TemporaryDirectory(prefix="korapy-api-cache-") as cache:
            env = {"KORAPY_CACHE": os.path.join(cache, "nowhere")}
            self.assertTrue(dashboardapi.production_installed(run=run, env=env))


if __name__ == "__main__":
    unittest.main()
