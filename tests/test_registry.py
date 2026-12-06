"""The agent registry and `korapy agent`: temp dirs and fake pid probes only."""

import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import cli, prompts, registry as reg, runtimes, settings

T0 = 1_800_000_000.0
HOST = "host-1"
CFG = reg.default_config()


def dead(_pid):
    return False


def alive(_pid):
    return True


def ticket(repo="lib", number=5, project=""):
    return reg.make_ticket(repo, number, project)


class RegistryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "agents")

    def register(self, agent_id="a1", runtime="omp", **kw):
        kw.setdefault("now", T0)
        kw.setdefault("host", HOST)
        kw.setdefault("cfg", CFG)
        return reg.register(agent_id, runtime, path=self.path, **kw)

    def states(self, now, **kw):
        kw.setdefault("alive", alive)
        kw.setdefault("host", HOST)
        return {e["id"]: s for e, s in reg.visible(now, CFG, path=self.path, **kw)}

    def entry(self, agent_id="a1"):
        (found,) = [e for e in reg.load_all(self.path) if e["id"] == agent_id]
        return found


class LifecycleTest(RegistryCase):
    def test_register_heartbeat_done(self):
        self.register(ticket=ticket(), note="start")
        reg.heartbeat("a1", note="phase 2", now=T0 + 30, path=self.path)
        found = self.entry()
        self.assertEqual(
            (found["note"], found["last_seen"], found["started_at"]), ("phase 2", T0 + 30, T0)
        )
        reg.done(
            "a1", outcome="failed", pr="https://example.com/pull/1", now=T0 + 60, path=self.path
        )
        self.assertEqual(self.states(T0 + 61), {"a1": reg.FINISHED})
        found = self.entry()
        self.assertEqual((found["outcome"], found["pr"]), ("failed", "https://example.com/pull/1"))
        with self.assertRaises(reg.RegistryError):
            reg.heartbeat("a1", now=T0 + 62, path=self.path)

    def test_reregister_keeps_start_until_done(self):
        self.register(now=T0)
        self.register(now=T0 + 100)
        self.assertEqual(self.entry()["started_at"], T0)
        reg.done("a1", now=T0 + 110, path=self.path)
        self.register(now=T0 + 200)
        found = self.entry()
        self.assertEqual((found["started_at"], found["ended_at"]), (T0 + 200, None))

    def test_bad_input_and_unknown_id(self):
        for bad in (
            {"runtime": "bogus"},
            {"ticket": {"repo": "lib"}},
            {"ticket": {"repo": "../x", "number": 1}},
            {"ticket": {"repo": "lib", "number": 0}},
            {"ticket": {"repo": "lib", "number": 1, "extra": 1}},
            {"ticket": "lib#1"},
        ):
            with self.subTest(bad=bad), self.assertRaises(reg.RegistryError):
                self.register(**bad)
        with self.assertRaises(reg.RegistryError):
            self.register(agent_id=" ")
        with self.assertRaises(reg.RegistryError):
            reg.heartbeat("nope", path=self.path)
        with self.assertRaises(reg.RegistryError):
            reg.done("nope", path=self.path)
        self.register()
        with self.assertRaises(reg.RegistryError):
            reg.done("a1", outcome="weird", path=self.path)

    def test_make_ticket(self):
        self.assertIsNone(reg.make_ticket(None, None, None))
        self.assertEqual(
            reg.make_ticket("lib", 3, "app"), {"project": "app", "repo": "lib", "number": 3}
        )
        for args in (("lib", None, None), (None, 3, None), (None, None, "app"), ("lib", 3, "a/b")):
            with self.subTest(args=args), self.assertRaises(reg.RegistryError):
                reg.make_ticket(*args)

    def test_awkward_ids_do_not_collide(self):
        self.register("a/b")
        self.register("a_b")
        self.register("." * 3)
        self.assertEqual(len(reg.load_all(self.path)), 3)

    def test_a_second_done_is_refused_and_keeps_the_first_outcome(self):
        self.register()
        reg.done("a1", outcome="ok", now=T0 + 1, path=self.path)
        with self.assertRaises(reg.RegistryError):
            reg.done("a1", outcome="failed", now=T0 + 2, path=self.path)
        self.assertEqual(self.entry()["outcome"], "ok")

    def test_timed_out_is_a_known_outcome(self):
        self.register()
        reg.done("a1", outcome="timed-out", now=T0 + 1, path=self.path)
        self.assertEqual(self.entry()["outcome"], "timed-out")

    def test_register_records_the_launch_limit(self):
        self.register(max_time_s=1800)
        self.assertEqual(self.entry()["max_time_s"], 1800)

    def test_reregister_without_a_limit_keeps_the_recorded_one(self):
        self.register(max_time_s=1800, now=T0)
        self.register(now=T0 + 100)
        self.assertEqual(self.entry()["max_time_s"], 1800)

    def test_a_bad_launch_limit_is_refused(self):
        for bad in (0, -5, True, "30m"):
            with self.subTest(bad=bad), self.assertRaises(reg.RegistryError):
                self.register(max_time_s=bad)

    def test_a_pid_below_one_is_refused(self):
        for pid in (0, -1, True):
            with self.subTest(pid=pid), self.assertRaises(reg.RegistryError):
                self.register(pid=pid)

    def test_entries_with_wrong_types_are_skipped(self):
        self.register()
        for name, bad in (
            ("num.json", {"id": 5, "ended_at": 1.0}),
            ("when.json", {"id": "w", "started_at": "yesterday"}),
            ("pid.json", {"id": "p", "pid": "12"}),
        ):
            with open(os.path.join(self.path, name), "w", encoding="utf-8") as handle:
                json.dump(bad, handle)
        self.assertEqual([e["id"] for e in reg.load_all(self.path)], ["a1"])
        self.register("b1", now=T0 + 1)
        self.assertEqual(sorted(e["id"] for e in reg.load_all(self.path)), ["a1", "b1"])

    def test_gc_removes_the_file_it_read_not_the_one_its_id_names(self):
        self.register("live", now=T0)
        old = dict(self.entry("live"), ended_at=T0 - 3 * reg.RETAIN_S)
        with open(os.path.join(self.path, "copy.json"), "w", encoding="utf-8") as handle:
            json.dump(old, handle)
        self.register("other", now=T0 + 1)
        names = sorted(os.listdir(self.path))
        self.assertEqual(names, [".lock", "live.json", "other.json"])

    def test_corrupt_files_are_skipped(self):
        self.register()
        with open(os.path.join(self.path, "junk.json"), "w", encoding="utf-8") as handle:
            handle.write("{nope")
        self.assertEqual([e["id"] for e in reg.load_all(self.path)], ["a1"])


class RuntimeNamesTest(RegistryCase):
    """The registry names runtimes the way the adapters do: one source."""

    def test_every_adapter_name_round_trips_through_the_registry(self):
        for name in runtimes.NAMES:
            with self.subTest(runtime=name):
                self.register(f"agent-{name}", runtime=name)
                (found,) = [e for e in reg.load_all(self.path) if e["id"] == f"agent-{name}"]
                self.assertEqual(found["runtime"], name)

    def test_the_registry_names_start_with_the_adapter_names(self):
        self.assertEqual(tuple(reg.RUNTIMES[: len(runtimes.NAMES)]), tuple(runtimes.NAMES))

    def test_the_old_adapter_alias_is_refused(self):
        self.assertNotIn("claude-code", reg.RUNTIMES)
        with self.assertRaises(reg.RegistryError):
            self.register("a1", runtime="claude-code")


class LivenessTest(RegistryCase):
    def test_stale_then_gone(self):
        self.register()
        self.assertEqual(self.states(T0 + 599), {"a1": reg.LIVE})
        self.assertEqual(self.states(T0 + 600), {"a1": reg.STALE})
        self.assertEqual(self.states(T0 + 3600), {})

    def test_heartbeat_revives_stale(self):
        self.register()
        reg.heartbeat("a1", now=T0 + 700, path=self.path)
        self.assertEqual(self.states(T0 + 701), {"a1": reg.LIVE})

    def test_dead_pid_is_gone_at_once(self):
        self.register(pid=4242)
        self.assertEqual(self.states(T0 + 1, alive=alive), {"a1": reg.LIVE})
        self.assertEqual(self.states(T0 + 1, alive=dead), {})

    def test_pid_of_another_host_is_not_probed(self):
        self.register(pid=4242, host="host-2")
        self.assertEqual(self.states(T0 + 1, alive=dead), {"a1": reg.LIVE})

    def test_done_beats_dead_pid_and_expires(self):
        self.register(pid=4242)
        reg.done("a1", now=T0 + 5, path=self.path)
        self.assertEqual(self.states(T0 + 6, alive=dead), {"a1": reg.FINISHED})
        self.assertEqual(self.states(T0 + 5 + reg.RETAIN_S + 1), {})

    def test_gone_files_are_collected_on_next_register(self):
        self.register("old", now=T0)
        self.register("new", now=T0 + 7200)
        self.assertEqual([e["id"] for e in reg.load_all(self.path)], ["new"])
        self.assertEqual(sorted(os.listdir(self.path)), [".lock", "new.json"])

    def test_a_real_pid_probe_never_signals(self):
        with mock.patch.object(reg.os, "kill") as kill:
            kill.side_effect = ProcessLookupError
            self.assertFalse(reg.pid_alive(4242))
        kill.assert_called_once_with(4242, 0)
        self.assertTrue(reg.pid_alive(os.getpid()))
        self.assertFalse(reg.pid_alive("x"))


class ConfigTest(unittest.TestCase):
    def resolved(self, **values):
        env = {f"KORAPY_REGISTRY_{k.upper()}": str(v) for k, v in values.items()}
        return settings.resolve(env=env)

    def test_defaults(self):
        self.assertEqual(
            reg.config(self.resolved()), {"stale_s": 600, "gone_s": 3600, "count_toward_cap": True}
        )
        self.assertEqual(reg.config(self.resolved()), CFG)

    def test_out_of_range_values_are_refused(self):
        for bad in ({"stale_s": 0}, {"gone_s": -1}, {"stale_s": 100, "gone_s": 50}):
            with self.subTest(bad=bad), self.assertRaises(settings.SettingsError):
                reg.config(self.resolved(**bad))

    def test_non_finite_bounds_are_refused(self):
        good = {
            "registry.stale_s": 600,
            "registry.gone_s": 3600,
            "registry.count_toward_cap": True,
        }
        for bad in (
            {"registry.stale_s": float("inf")},
            {"registry.stale_s": float("nan")},
            {"registry.gone_s": float("inf")},
            {"registry.gone_s": float("nan")},
        ):
            with self.subTest(bad=bad), self.assertRaises(settings.SettingsError):
                reg.config({**good, **bad})

    def test_a_project_file_may_set_registry_keys(self):
        resolved = settings.resolve(project={"registry": {"stale_s": 30}}, env={})
        self.assertEqual(resolved["registry.stale_s"], 30)

    def test_every_settings_provider_is_listed(self):
        src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
        found = set()
        for here, _, names in os.walk(os.path.join(src, "korapy")):
            for name in names:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(here, name)
                with open(path, encoding="utf-8") as handle:
                    if re.search(r"^settings\.register\(", handle.read(), re.MULTILINE):
                        module = os.path.relpath(path, src)[: -len(".py")].replace(os.sep, ".")
                        # A package's __init__ is the package itself, as PROVIDERS names it.
                        module = module.removesuffix(".__init__")
                        found.add(module)
        self.assertEqual(found, set(settings.PROVIDERS))


class CapTest(RegistryCase):
    """Only live ticket workers count; one ticket is one slot."""

    def counted(self, now=T0 + 1, cfg=CFG):
        return reg.counted_tickets(now, cfg, self.path, alive, HOST)

    def test_a_ticket_counts_and_no_ticket_never_does(self):
        self.register("worker", ticket=ticket())
        self.register("reviewer")
        self.register("coordinator", runtime="human")
        self.assertEqual(self.counted(), {("lib", 5)})

    def test_two_agents_on_one_ticket_are_one_slot(self):
        self.register("w1", ticket=ticket())
        self.register("w2", runtime="omp", ticket=ticket())
        self.register("w3", ticket=ticket(number=6))
        self.register("w4", ticket=ticket(project="other"))
        self.register("w5", ticket=ticket(repo="app"))
        self.assertEqual(self.counted(), {("lib", 5), ("lib", 6), ("app", 5)})

    def test_an_explicit_and_an_inferred_ticket_are_one_slot(self):
        self.register("w1", ticket=ticket(project="proj"))
        self.register("w2")
        reg.heartbeat("w2", ticket=ticket(), now=T0, path=self.path)
        self.assertEqual(self.counted(), {("lib", 5)})

    def test_another_hosts_agents_never_count(self):
        self.register("w1", ticket=ticket(), host="host-2")
        self.assertEqual(self.counted(), set())

    def test_stale_finished_and_disabled_do_not_count(self):
        self.register("w1", ticket=ticket(number=1))
        self.register("w2", ticket=ticket(number=2))
        reg.done("w2", now=T0 + 1, path=self.path)
        self.assertEqual(self.counted(), {("lib", 1)})
        self.assertEqual(self.counted(now=T0 + 601), set())
        self.assertEqual(self.counted(cfg=dict(CFG, count_toward_cap=False)), set())


class TicketSourceTest(RegistryCase):
    def test_a_heartbeat_ticket_fills_an_empty_slot_as_inferred(self):
        self.register()
        reg.heartbeat("a1", ticket=ticket(), now=T0 + 1, path=self.path)
        self.assertEqual(
            (self.entry()["ticket"], self.entry()["ticket_source"]), (ticket(), reg.INFERRED)
        )
        self.assertEqual(reg.counted_tickets(T0 + 2, CFG, self.path, alive, HOST), {("lib", 5)})

    def test_a_heartbeat_ticket_corrects_an_older_inference(self):
        self.register()
        reg.heartbeat("a1", ticket=ticket(number=1), now=T0 + 1, path=self.path)
        reg.heartbeat("a1", ticket=ticket(number=2), now=T0 + 2, path=self.path)
        self.assertEqual(self.entry()["ticket"]["number"], 2)

    def test_a_heartbeat_ticket_never_overrides_an_explicit_register(self):
        self.register(ticket=ticket())
        reg.heartbeat("a1", ticket=ticket(number=6), now=T0 + 1, path=self.path)
        self.assertEqual(
            (self.entry()["ticket"], self.entry()["ticket_source"]), (ticket(), reg.EXPLICIT)
        )

    def test_a_bad_heartbeat_ticket_is_rejected(self):
        self.register()
        with self.assertRaises(reg.RegistryError):
            reg.heartbeat("a1", ticket={"repo": "lib"}, path=self.path)

    def test_reregister_without_a_ticket_keeps_it_and_its_source(self):
        self.register(ticket=ticket())
        self.register(now=T0 + 10)
        self.assertEqual(
            (self.entry()["ticket"], self.entry()["ticket_source"]), (ticket(), reg.EXPLICIT)
        )
        self.register("b", now=T0)
        reg.heartbeat("b", ticket=ticket(number=6), now=T0 + 1, path=self.path)
        self.register("b", now=T0 + 10)
        self.assertEqual(self.entry("b")["ticket_source"], reg.INFERRED)

    def test_reregister_with_a_ticket_is_explicit_again(self):
        self.register()
        reg.heartbeat("a1", ticket=ticket(number=6), now=T0 + 1, path=self.path)
        self.register(ticket=ticket(), now=T0 + 10)
        self.assertEqual(
            (self.entry()["ticket"], self.entry()["ticket_source"]), (ticket(), reg.EXPLICIT)
        )


class RoleTest(RegistryCase):
    def test_the_role_is_recorded_and_reads_back(self):
        self.register(role="reviewer")
        self.assertEqual(self.entry()["role"], "reviewer")
        self.register("w1", role="worker")
        self.assertEqual(self.entry("w1")["role"], "worker")

    def test_no_role_reads_as_none(self):
        self.register()
        self.assertIsNone(self.entry()["role"])

    def test_an_unknown_role_is_refused(self):
        with self.assertRaises(reg.RegistryError):
            self.register(role="auditor")
        with self.assertRaises(reg.RegistryError):
            self.register(role="")

    def test_reregister_without_a_role_keeps_it(self):
        self.register(role="reviewer")
        self.register(now=T0 + 10)
        self.assertEqual(self.entry()["role"], "reviewer")

    def test_reregister_with_a_role_replaces_it(self):
        self.register(role="reviewer")
        self.register(role="worker", now=T0 + 10)
        self.assertEqual(self.entry()["role"], "worker")

    def test_the_model_is_recorded_and_reads_back(self):
        self.register(model="m1")
        self.assertEqual(self.entry()["model"], "m1")

    def test_no_model_reads_as_none(self):
        self.register()
        self.assertIsNone(self.entry()["model"])

    def test_reregister_without_a_model_keeps_it(self):
        self.register(model="m1")
        self.register(now=T0 + 10)
        self.assertEqual(self.entry()["model"], "m1")

    def test_reregister_with_a_model_replaces_it(self):
        self.register(model="m1")
        self.register(model="m2", now=T0 + 10)
        self.assertEqual(self.entry()["model"], "m2")


class StartedByTest(RegistryCase):
    def test_the_starter_is_recorded_and_reads_back(self):
        self.register(started_by="loop")
        self.assertEqual(self.entry()["started_by"], "loop")
        self.register("w1", started_by="coordinator")
        self.assertEqual(self.entry("w1")["started_by"], "coordinator")
        self.register("h1", started_by="hand")
        self.assertEqual(self.entry("h1")["started_by"], "hand")

    def test_no_starter_reads_as_none(self):
        self.register()
        self.assertIsNone(self.entry()["started_by"])

    def test_an_unknown_starter_is_refused(self):
        for bad in ("person", "", "LOOP", True, 123):
            with self.subTest(bad=bad), self.assertRaises(reg.RegistryError):
                self.register(started_by=bad)

    def test_reregister_without_a_starter_keeps_it(self):
        self.register(started_by="loop")
        self.register(now=T0 + 10)
        self.assertEqual(self.entry()["started_by"], "loop")

    def test_reregister_with_a_starter_replaces_it(self):
        self.register(started_by="loop")
        self.register(started_by="hand", now=T0 + 10)
        self.assertEqual(self.entry()["started_by"], "hand")

    def test_a_fresh_run_after_done_starts_without_a_starter(self):
        self.register(started_by="loop")
        reg.done("a1", now=T0 + 10, path=self.path)
        self.register(now=T0 + 20)
        found = self.entry()
        self.assertIsNone(found["started_by"])
        self.assertEqual(found["started_at"], T0 + 20)


class ProfileFieldTest(RegistryCase):
    def test_the_profile_is_recorded_and_reads_back(self):
        self.register(profile="fast")
        self.assertEqual(self.entry()["profile"], "fast")

    def test_no_profile_reads_as_none(self):
        self.register()
        self.assertIsNone(self.entry()["profile"])

    def test_a_bad_profile_is_refused(self):
        for bad in ("", 123, True):
            with self.subTest(bad=bad), self.assertRaises(reg.RegistryError):
                self.register(profile=bad)

    def test_reregister_without_a_profile_keeps_it(self):
        self.register(profile="fast")
        self.register(now=T0 + 10)
        self.assertEqual(self.entry()["profile"], "fast")

    def test_reregister_with_a_profile_replaces_it(self):
        self.register(profile="fast")
        self.register(profile="slim", now=T0 + 10)
        self.assertEqual(self.entry()["profile"], "slim")


class CliTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"KORAPY_STATE": tmp.name, "KORAPY_CONFIG": os.path.join(tmp.name, "none")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        for key in [k for k in os.environ if k.startswith("KORAPY_REGISTRY_")]:
            os.environ.pop(key)
        self.dir = os.path.join(tmp.name, "agents")

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["agent", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_register_list_heartbeat_done(self):
        code, out, _ = self.run_cli(
            "register", "w1", "--runtime", "omp", "--repo", "lib", "--number", "5", "--note", "go"
        )
        self.assertEqual((code, out), (0, "registered w1\n"))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "w1.json")))
        code, out, _ = self.run_cli("list")
        self.assertEqual((code, out), (0, "w1  omp  live  lib 5  go\n"))
        self.assertEqual(self.run_cli("heartbeat", "w1", "--note", "tests")[0], 0)
        code, out, _ = self.run_cli("list", "--json")
        (row,) = json.loads(out)
        self.assertEqual((row["note"], row["status"]), ("tests", "live"))
        code, out, _ = self.run_cli("done", "w1", "--outcome", "stopped")
        self.assertEqual((code, out), (0, "w1 done (stopped)\n"))
        self.assertIn("finished", self.run_cli("list")[1])

    def test_an_empty_registry_lists_nothing(self):
        self.assertEqual(self.run_cli("list")[:2], (0, "no registered agents\n"))

    def test_register_with_a_role_records_it(self):
        code, out, _ = self.run_cli("register", "w1", "--runtime", "omp", "--role", "reviewer")
        self.assertEqual((code, out), (0, "registered w1\n"))
        with open(os.path.join(self.dir, "w1.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["role"], "reviewer")

    def test_register_without_a_role_leaves_it_unknown(self):
        code, _, _ = self.run_cli("register", "w1", "--runtime", "omp")
        self.assertEqual(code, 0)
        with open(os.path.join(self.dir, "w1.json"), encoding="utf-8") as handle:
            self.assertIsNone(json.load(handle)["role"])

    def test_register_with_a_bad_role_is_a_usage_error(self):
        code, _, err = self.run_cli("register", "w1", "--runtime", "omp", "--role", "auditor")
        self.assertEqual(code, 4)
        for role in prompts.ROLES:
            self.assertIn(role, err)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "w1.json")))

    def test_reregister_without_a_role_keeps_it_from_the_cli(self):
        self.assertEqual(
            self.run_cli("register", "w1", "--runtime", "omp", "--role", "worker")[0], 0
        )
        code, _, _ = self.run_cli("register", "w1", "--runtime", "omp")
        self.assertEqual(code, 0)
        with open(os.path.join(self.dir, "w1.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["role"], "worker")
        self.assertEqual(
            self.run_cli("register", "w1", "--runtime", "omp", "--role", "reviewer")[0], 0
        )
        with open(os.path.join(self.dir, "w1.json"), encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["role"], "reviewer")

    def test_cli_roles_reach_the_snapshot_summary(self):
        import time

        from korapy import snapshot

        self.assertEqual(
            self.run_cli("register", "w1", "--runtime", "omp", "--role", "worker")[0], 0
        )
        self.assertEqual(
            self.run_cli("register", "r1", "--runtime", "omp", "--role", "reviewer")[0],
            0,
        )
        view = reg.visible(time.time(), CFG, path=self.dir, alive=alive)
        doc = snapshot.build(
            time.time(),
            HOST,
            view,
            {},
            {
                "admission.total_cap": 4,
                "admission.repo_cap": 1,
                "registry.count_toward_cap": True,
            },
            usage_fn=lambda path: (1000, 400, 600),
            drive_view={},
            resources_view={},
            tickets_view=[],
        )
        self.assertEqual(doc["agents_summary"]["by_role"], {"worker": 1, "reviewer": 1})
        self.assertEqual(
            {row["id"]: row["role"] for row in doc["agents"]},
            {"w1": "worker", "r1": "reviewer"},
        )


class UsableBoundTest(unittest.TestCase):
    """Ticket 1699: one usable-bound owner for the watermark judges."""

    def test_usable_bound_owns_the_predicate(self):
        self.assertTrue(reg.usable_bound(600))
        self.assertTrue(reg.usable_bound(0.5))
        for bad in (True, False, 0, -1, "soon", float("inf"), float("nan")):
            with self.subTest(bad=bad):
                self.assertFalse(reg.usable_bound(bad))


class BusyCommandTest(unittest.TestCase):
    """Ticket 1089: the busy-command predicate over a unit's process tree."""

    def proc(self, age_s, cpu_s=0.0, argv=("make", "check"), pid=101):
        return {"pid": pid, "age_s": age_s, "cpu_s": cpu_s, "argv": list(argv)}

    def test_child_younger_than_the_heartbeat_is_busy(self):
        got = reg.busy_command([self.proc(840)], 900)
        self.assertEqual(got, {"name": "make check", "age_s": 840, "pid": 101})

    def test_child_just_after_the_heartbeat_counts_within_grace(self):
        got = reg.busy_command([self.proc(900 + reg.SPAWN_GRACE_S)], 900)
        self.assertIsNotNone(got)

    def test_child_older_than_grace_is_idle(self):
        self.assertIsNone(reg.busy_command([self.proc(900 + reg.SPAWN_GRACE_S + 1)], 900))

    def test_lifetime_cpu_high_with_no_advance_reads_idle(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        self.assertIsNone(reg.busy_command(procs, 900, prev=(300.0, T0 - 300), now=T0))
        self.assertIsNone(reg.busy_command(procs, 900, prev=None, now=T0))
        self.assertIsNone(reg.busy_command(procs, 900))

    def test_cpu_advancing_reads_busy(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        got = reg.busy_command(procs, 900, prev=(100.0, T0 - 300), now=T0)
        self.assertEqual(got, {"name": "make check", "age_s": 2000, "pid": 101})

    def test_cpu_advance_needs_an_ordered_sample(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        self.assertIsNone(reg.busy_command(procs, 900, prev=(100.0, T0), now=T0))
        self.assertIsNone(reg.busy_command(procs, 900, prev=(100.0, T0 + 10), now=T0))
        self.assertIsNone(reg.busy_command(procs, 900, prev=(299.5, T0 - 300), now=T0))
        self.assertIsNone(reg.busy_command(procs, 900, prev=("hot", T0 - 300), now=T0))
        self.assertIsNone(reg.busy_command(procs, 900, prev=(100.0, T0 - 300), now=None))

    def test_cpu_advance_rejects_a_sample_older_than_the_stale_window(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        self.assertIsNone(
            reg.busy_command(procs, 900, prev=(100.0, T0 - 3600), now=T0, stale_s=600)
        )
        got = reg.busy_command(procs, 900, prev=(100.0, T0 - 300), now=T0, stale_s=600)
        self.assertEqual(got, {"name": "make check", "age_s": 2000, "pid": 101})

    def test_cpu_advance_at_exactly_the_stale_window_reads_idle(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        self.assertIsNone(reg.busy_command(procs, 900, prev=(100.0, T0 - 600), now=T0, stale_s=600))

    def test_non_finite_bound_reads_the_registry_default(self):
        default = reg.default_config()["stale_s"]
        procs = [self.proc(2000, cpu_s=300.0)]
        for bound in (float("inf"), float("nan")):
            with self.subTest(bound=bound):
                self.assertIsNone(
                    reg.busy_command(
                        procs, 900, prev=(100.0, T0 - 2 * default), now=T0, stale_s=bound
                    )
                )
                got = reg.busy_command(
                    procs, 900, prev=(100.0, T0 - default / 2), now=T0, stale_s=bound
                )
                self.assertEqual(got, {"name": "make check", "age_s": 2000, "pid": 101})

    def test_cpu_advance_without_a_bound_keeps_any_age_sample(self):
        procs = [self.proc(2000, cpu_s=300.0)]
        got = reg.busy_command(procs, 900, prev=(100.0, T0 - 3600), now=T0)
        self.assertEqual(got, {"name": "make check", "age_s": 2000, "pid": 101})

    def test_cold_old_child_is_idle(self):
        self.assertIsNone(reg.busy_command([self.proc(2000, cpu_s=1)], 900))

    def test_youngest_busy_child_wins(self):
        procs = [self.proc(800, pid=101), self.proc(100, pid=102, argv=("pytest",))]
        got = reg.busy_command(procs, 900)
        self.assertEqual(got["pid"], 102)

    def test_advancing_tree_names_the_youngest_child(self):
        procs = [
            self.proc(2000, cpu_s=200.0, pid=101),
            self.proc(1500, cpu_s=100.0, pid=102, argv=("pytest",)),
        ]
        got = reg.busy_command(procs, 900, prev=(100.0, T0 - 300), now=T0)
        self.assertEqual(got["pid"], 102)

    def test_empty_or_unreadable_inputs_are_idle(self):
        self.assertIsNone(reg.busy_command([], 900))
        self.assertIsNone(reg.busy_command(None, 900))
        self.assertIsNone(reg.busy_command([self.proc(10)], "soon"))
        self.assertIsNone(reg.busy_command([self.proc(10)], True))
        self.assertIsNone(reg.busy_command([{"pid": 1}], 900))


class UnitLivenessTest(RegistryCase):
    """Ticket 1089: liveness judges the unit, not the heartbeat alone."""

    UNIT = "korapy-agent-lib-5"
    PREFIX = "korapy-agent-"

    def register_unit(self, **kw):
        kw.setdefault("now", T0)
        kw.setdefault("host", HOST)
        kw.setdefault("cfg", CFG)
        return reg.register(self.UNIT, "omp", path=self.path, **kw)

    def tree(self, alive=True, procs=()):
        return {"alive": alive, "procs": list(procs)}

    def busy(self, age_s=840, cpu_s=5.0):
        return {"pid": 101, "age_s": age_s, "cpu_s": cpu_s, "argv": ["make", "check"]}

    def states(self, now, trees=None, **kw):
        kw.setdefault("alive", alive)
        kw.setdefault("host", HOST)
        return {e["id"]: s for e, s in reg.visible(now, CFG, path=self.path, trees=trees, **kw)}

    def test_busy_unit_with_a_stale_heartbeat_stays_live(self):
        self.register_unit()
        trees = {self.UNIT: self.tree(procs=[self.busy()])}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.LIVE})

    def test_old_hot_child_with_no_advance_stays_stale(self):
        self.register_unit()
        old = {"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}
        trees = {self.UNIT: self.tree(procs=[old])}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.STALE})

    def test_old_child_with_advancing_cpu_stays_live(self):
        self.register_unit()
        stamped = reg.record_tree_cpu(
            reg.load_all(self.path),
            {
                self.UNIT: self.tree(
                    procs=[{"pid": 101, "age_s": 1700.0, "cpu_s": 100.0, "argv": ["make", "check"]}]
                )
            },
            T0 + 600,
            path=self.path,
        )
        self.assertEqual(stamped, 1)
        old = {"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}
        trees = {self.UNIT: self.tree(procs=[old])}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.LIVE})

    def test_advancing_cpu_from_a_sample_older_than_stale_stays_stale(self):
        self.register_unit()
        stamped = reg.record_tree_cpu(
            reg.load_all(self.path),
            {
                self.UNIT: self.tree(
                    procs=[{"pid": 101, "age_s": 1100.0, "cpu_s": 100.0, "argv": ["make", "check"]}]
                )
            },
            T0,
            path=self.path,
        )
        self.assertEqual(stamped, 1)
        old = {"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}
        trees = {self.UNIT: self.tree(procs=[old])}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.STALE})

    def test_recorded_watermark_survives_reregister_but_not_a_fresh_run(self):
        self.register_unit()
        reg.record_tree_cpu(
            reg.load_all(self.path),
            {self.UNIT: self.tree(procs=[self.busy()])},
            T0 + 100,
            path=self.path,
        )
        self.assertIsNotNone(reg.prev_cpu_sample(self.entry(self.UNIT)))
        self.register_unit(now=T0 + 200)
        self.assertIsNotNone(reg.prev_cpu_sample(self.entry(self.UNIT)))
        reg.done(self.UNIT, now=T0 + 300, path=self.path)
        self.register_unit(now=T0 + 400)
        self.assertIsNone(reg.prev_cpu_sample(self.entry(self.UNIT)))

    def test_record_ignores_dead_and_unreadable_trees(self):
        self.register_unit()
        self.register("codex-abc", now=T0)
        stamped = reg.record_tree_cpu(
            reg.load_all(self.path),
            {
                self.UNIT: self.tree(alive=False),
                "codex-abc": {"alive": True, "procs": None},
                "missing": self.tree(procs=[self.busy()]),
            },
            T0 + 100,
            path=self.path,
        )
        self.assertEqual(stamped, 0)
        self.assertIsNone(reg.prev_cpu_sample(self.entry(self.UNIT)))
        self.assertIsNone(reg.prev_cpu_sample(self.entry("codex-abc")))

    def test_prev_sample_needs_both_fields(self):
        self.assertIsNone(reg.prev_cpu_sample({}))
        self.assertIsNone(reg.prev_cpu_sample({"unit_cpu_s": 10.0}))
        self.assertIsNone(reg.prev_cpu_sample({"unit_cpu_s": True, "unit_cpu_at": T0}))
        self.assertEqual(reg.prev_cpu_sample({"unit_cpu_s": 10.0, "unit_cpu_at": T0}), (10.0, T0))

    def test_idle_unit_with_a_stale_heartbeat_stays_stale(self):
        self.register_unit()
        trees = {self.UNIT: self.tree()}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.STALE})

    def test_without_a_unit_table_nothing_changes(self):
        self.register_unit()
        self.assertEqual(self.states(T0 + 900), {self.UNIT: reg.STALE})
        self.assertEqual(self.states(T0 + 900, trees={}), {self.UNIT: reg.STALE})
        self.assertEqual(
            self.states(T0 + 10, trees={self.UNIT: self.tree()}), {self.UNIT: reg.LIVE}
        )

    def test_tree_without_an_alive_key_reads_heartbeat_only(self):
        self.register_unit()
        self.assertEqual(self.states(T0 + 900, trees={self.UNIT: {}}), {self.UNIT: reg.STALE})
        self.assertEqual(self.states(T0 + 10, trees={self.UNIT: {}}), {self.UNIT: reg.LIVE})

    def test_alive_unit_with_unknown_procs_reads_heartbeat_only(self):
        self.register_unit()
        trees = {self.UNIT: {"alive": True, "procs": None}}
        self.assertEqual(self.states(T0 + 900, trees=trees), {self.UNIT: reg.STALE})
        self.assertEqual(self.states(T0 + 10, trees=trees), {self.UNIT: reg.LIVE})

    def test_dead_unit_is_gone(self):
        self.register_unit()
        trees = {self.UNIT: self.tree(alive=False)}
        self.assertEqual(self.states(T0 + 10, trees=trees), {})

    def test_a_dead_unit_never_outruns_a_finished_entry(self):
        self.register_unit()
        reg.done(self.UNIT, now=T0 + 5, path=self.path)
        trees = {self.UNIT: self.tree(alive=False)}
        self.assertEqual(self.states(T0 + 6, trees=trees), {self.UNIT: reg.FINISHED})

    def test_gone_heartbeat_stays_gone_even_when_busy(self):
        self.register_unit()
        trees = {self.UNIT: self.tree(procs=[self.busy()])}
        self.assertEqual(self.states(T0 + 3600, trees=trees), {})

    def test_unit_reading_of_another_host_is_ignored(self):
        self.register_unit(host="host-2")
        trees = {self.UNIT: self.tree(alive=False)}
        self.assertEqual(self.states(T0 + 10, trees=trees, alive=alive), {self.UNIT: reg.LIVE})

    def test_table_entries_for_other_units_change_nothing(self):
        self.register("codex-abc")
        trees = {self.UNIT: self.tree(alive=False)}
        self.assertEqual(self.states(T0 + 10, trees=trees), {"codex-abc": reg.LIVE})


class CliUsageTest(CliTest):
    def test_usage_errors_exit_4(self):
        self.assertEqual(self.run_cli("heartbeat", "nobody")[0], 4)
        self.assertEqual(self.run_cli("register", "w1", "--runtime", "omp", "--repo", "lib")[0], 4)
        self.assertEqual(self.run_cli("register", "w1", "--runtime", "bogus")[0], 4)
        with mock.patch.dict(os.environ, {"KORAPY_REGISTRY_GONE_S": "1"}):
            code, _, err = self.run_cli("list")
        self.assertEqual(code, 4)
        self.assertIn("gone_s", err)


if __name__ == "__main__":
    unittest.main()
