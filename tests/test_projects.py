"""The host project registry, and launch admission across projects."""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from korapy import admission, cli, launch, paths, projects, registry, settings, units
from tests.test_reviewrecord import git_in


def korapy_toml(cap):
    return f"""\
[agents]
cap = {cap}

[[repo]]
name = "lib"
clone = {{ path = "clones/lib" }}
"""


def roomy(path):
    """A `usage` fake with acres free: the disk gate never fires."""
    return (100 * 1024**3, 10 * 1024**3, 90 * 1024**3)


class HostCase(unittest.TestCase):
    """Two ops roots, a temp config/state tree, and a fake service manager."""

    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-projects-"))
        self.roots = {}
        for name in ("project-a", "project-b"):
            self.roots[name] = os.path.join(self.tmp, "roots", name)
        self.units = {}

        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        env = dict(kept)
        env.update(
            KORAPY_STATE=os.path.join(self.tmp, "state"),
            KORAPY_SESSIONS=os.path.join(self.tmp, "sessions"),
            KORAPY_CONFIG=os.path.join(self.tmp, "config"),
            KORAPY_CACHE=os.path.join(self.tmp, "cache"),
        )
        self.enterContext(mock.patch.dict(os.environ, env, clear=True))

    def list_fn(self, prefix):
        return [(name, state, "running") for name, state in self.units.items()]

    def add_units(self, prefix, *numbers):
        for number in numbers:
            self.units[f"{prefix}lib-{number}"] = "active"

    def make_root(self, name, cap=2):
        root = self.roots[name]
        os.makedirs(os.path.join(root, "clones"), exist_ok=True)
        clone = os.path.join(root, "clones", "lib")
        if not os.path.isdir(os.path.join(clone, ".git")):
            origin = os.path.join(self.tmp, f"{name}-lib.git")
            seed = os.path.join(self.tmp, f"{name}-seed")
            git_in(self.tmp, "init", "-q", "--bare", "-b", "main", origin)
            git_in(self.tmp, "init", "-q", "-b", "main", seed)
            git_in(seed, "commit", "-q", "--allow-empty", "-m", "one")
            git_in(seed, "remote", "add", "origin", origin)
            git_in(seed, "push", "-q", "origin", "main")
            git_in(self.tmp, "clone", "-q", origin, clone)
        with open(os.path.join(root, settings.PROJECT_FILE), "w", encoding="utf-8") as h:
            h.write(korapy_toml(cap))
        return root

    def write_host(self, total_cap):
        config = os.path.join(os.environ["KORAPY_CONFIG"], "config.toml")
        os.makedirs(os.path.dirname(config), exist_ok=True)
        with open(config, "w", encoding="utf-8") as h:
            h.write(f"[admission]\ntotal_cap = {total_cap}\n")

    def write_project(self, name, raw=None, **fields):
        directory = projects.projects_dir()
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, f"{name}.toml")
        if raw is not None:
            text = raw
        else:
            merged = {
                "name": name,
                "unit_prefix": f"{name}-agent",
                "root": self.roots[name],
                "floor": 0,
            }
            merged.update(fields)
            lines = []
            for key, value in merged.items():
                lines.append(f"{key} = {value!r}" if isinstance(value, str) else f"{key} = {value}")
            text = "\n".join(lines) + "\n"
        with open(path, "w", encoding="utf-8") as h:
            h.write(text)
        return path

    def target(self, name):
        return launch.target(self.roots[name], "lib")


class LoadTest(HostCase):
    def test_a_missing_registry_dir_is_an_empty_list(self):
        self.assertEqual(projects.load_all(), [])

    def test_projects_load_sorted_with_defaults(self):
        self.write_project("project-b", ceiling=2)
        self.write_project("project-a")
        with open(os.path.join(projects.projects_dir(), "notes.txt"), "w") as h:
            h.write("not a registration\n")
        found = projects.load_all()
        self.assertEqual([p.name for p in found], ["project-a", "project-b"])
        first = found[0]
        self.assertEqual(first.unit_prefix, "project-a-agent-")
        self.assertEqual(first.root, self.roots["project-a"])
        self.assertEqual(first.floor, 0)
        self.assertIsNone(first.ceiling)
        self.assertEqual((found[1].floor, found[1].ceiling), (0, 2))

    def test_each_bad_file_names_itself(self):
        bad = [
            "not toml = [",
            'unit_prefix = "project-a-agent"\nroot = "/srv/ops/project-a"\n',
            'name = "other"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/project-a"\n',
            'name = "project-a"\nroot = "/srv/ops/project-a"\n',
            'name = "project-a"\nunit_prefix = 3\nroot = "/srv/ops/project-a"\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = 3\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "rel/path"\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/a"\nfloor = -1\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/a"\nfloor = "1"\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/a"\nfloor = true\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/a"\nceiling = -2\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\nroot = "/srv/ops/a"\nfloor = 2\nceiling = 1\n',
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                path = self.write_project("project-a", raw=raw)
                with self.assertRaises(projects.ProjectsError) as ctx:
                    projects.load_all()
                self.assertIn(path, str(ctx.exception))
                os.remove(path)

    def test_a_plain_name_is_required_even_when_it_matches_the_stem(self):
        path = self.write_project("a!", raw='name = "a!"\nunit_prefix = "x"\nroot = "/srv/ops/a"\n')
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.load_all()
        self.assertIn(path, str(ctx.exception))

    def test_an_unknown_top_level_key_names_the_file_and_key(self):
        path = self.write_project(
            "project-a",
            raw='name = "project-a"\nunit_prefix = "project-a-agent"\n'
            'root = "/srv/ops/a"\nflor = 2\n',
        )
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.load_all()
        self.assertIn(path, str(ctx.exception))
        self.assertIn("flor", str(ctx.exception))
        self.assertIn("floor", str(ctx.exception))

    def test_a_misspelled_share_header_does_not_load_silently(self):
        for raw in (
            'name = "project-a"\nunit_prefix = "project-a-agent"\n'
            'root = "/srv/ops/a"\n[resource]\nweight = 1\n',
            'name = "project-a"\nunit_prefix = "project-a-agent"\n'
            'root = "/srv/ops/a"\n[resources.project]\nweight = 1\n',
        ):
            with self.subTest(raw=raw):
                path = self.write_project("project-a", raw=raw)
                with self.assertRaises(projects.ProjectsError) as ctx:
                    projects.load_all()
                self.assertIn(path, str(ctx.exception))
                os.remove(path)

    def test_a_duplicate_unit_prefix_names_the_second_file(self):
        self.write_project("project-a")
        second = self.write_project("project-b", unit_prefix="project-a-agent")
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.load_all()
        self.assertIn(second, str(ctx.exception))

    def test_prefixes_that_only_differ_by_the_separator_collide(self):
        self.write_project("project-a", unit_prefix="shared-agent-")
        second = self.write_project("project-b", unit_prefix="shared-agent")
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.load_all()
        self.assertIn(second, str(ctx.exception))

    def test_a_registration_error_is_a_configuration_error(self):
        self.assertEqual(projects.ProjectsError.exit_code, 4)


class TerminatedTest(unittest.TestCase):
    def test_a_prefix_without_a_separator_gains_one(self):
        self.assertEqual(projects.terminated("project-a-agent"), "project-a-agent-")

    def test_a_terminated_prefix_is_unchanged(self):
        self.assertEqual(projects.terminated("project-a-agent-"), "project-a-agent-")


class ForRootTest(HostCase):
    def test_roots_resolve_by_realpath(self):
        self.write_project("project-a")
        self.write_project("project-b")
        found = projects.for_root(os.path.join(self.roots["project-a"], "sub", ".."))
        assert found is not None
        self.assertEqual(found.name, "project-a")
        self.assertIsNone(projects.for_root(os.path.join(self.tmp, "elsewhere")))
        self.assertIsNone(projects.for_root(None))


class LimitsTest(HostCase):
    def test_limits_carry_floors_and_clamp_ceilings(self):
        table = projects.limits(
            [
                projects.Project("project-a", "pa-", "/srv/ops/a", floor=1, ceiling=5),
                projects.Project("project-b", "pb-", "/srv/ops/b"),
            ],
            total_cap=3,
            repo_cap=0,
        )
        self.assertEqual(table.total, 3)
        self.assertEqual(table.projects["project-a"], {"floor": 1, "ceiling": 3})
        self.assertEqual(table.projects["project-b"], {"floor": 0, "ceiling": None})

    def test_limits_default_holds_the_registered_reserve(self):
        # One fact, one place: an omitted reserve keeps the holdback
        # instead of silently disabling it.
        table = projects.limits(
            [projects.Project("project-a", "pa-", "/srv/ops/a")],
            total_cap=3,
            repo_cap=0,
        )
        self.assertEqual(table.reserve, admission.DEFAULT_RESERVE_FOR_RESUMES)
        self.assertEqual(table.reserve, settings.REGISTRY["admission.reserve_for_resumes"].default)

    def test_floors_above_the_total_are_rejected(self):
        with self.assertRaises(admission.LimitsError) as ctx:
            projects.limits(
                [
                    projects.Project("project-a", "pa-", "/srv/ops/a", floor=2),
                    projects.Project("project-b", "pb-", "/srv/ops/b", floor=2),
                ],
                total_cap=3,
                repo_cap=0,
            )
        self.assertEqual(ctx.exception.exit_code, 4)
        self.assertIn("4", str(ctx.exception))
        self.assertIn("admission.total_cap", str(ctx.exception))


class BudgetSharesTest(unittest.TestCase):
    """The resource shares for the host budget split: a ceiling of 0 reserves nothing.

    The one resolver for which projects share the budget: the budget
    derivation, the slice reconciliation and the doctor row all read it.
    A project whose effective cap is 0 (a ceiling of 0, or no slots in
    the host total at all) keeps its name but takes no weighted share
    and no floor, so the split divides the budget among the projects
    that can start agents.
    """

    def project(self, name, ceiling=None, resources=None, floor=0):
        return projects.Project(
            name=name,
            unit_prefix=f"{name}-",
            root=f"/srv/ops/{name}",
            floor=floor,
            ceiling=ceiling,
            eligibility=None,
            resources=resources,
        )

    def test_table(self):
        nothing = {
            "weight": 0,
            "cpu_floor_m": 0,
            "memory_floor_mb": 0,
            "pids_floor": 0,
            "cpu_ceiling_m": None,
            "memory_ceiling_mb": None,
            "pids_ceiling": None,
        }
        cases = [
            (
                "an uncapped project keeps its share table",
                [self.project("web", resources={"weight": 1, "cpu_floor_m": 500})],
                4,
                {"web": {"weight": 1, "cpu_floor_m": 500}},
            ),
            (
                "a count floor rides along when the project shares",
                [
                    self.project(
                        "web",
                        floor=1,
                        ceiling=2,
                        resources={"weight": 1},
                    )
                ],
                4,
                {"web": {"weight": 1}},
            ),
            (
                "a missing resources table reads as empty",
                [self.project("web")],
                4,
                {"web": {}},
            ),
            (
                "a ceiling above the total still shares",
                [self.project("web", ceiling=9, resources={"weight": 2})],
                4,
                {"web": {"weight": 2}},
            ),
            (
                "a ceiling at the total still shares",
                [self.project("web", ceiling=4, resources={"weight": 2})],
                4,
                {"web": {"weight": 2}},
            ),
            (
                "a ceiling of 0 takes no weight and no floor",
                [
                    self.project(
                        "web",
                        resources={"weight": 1},
                    ),
                    self.project(
                        "shadow",
                        ceiling=0,
                        resources={
                            "weight": 1,
                            "cpu_floor_m": 500,
                            "memory_floor_mb": 1024,
                            "pids_floor": 4,
                        },
                    ),
                ],
                4,
                {"web": {"weight": 1}, "shadow": dict(nothing)},
            ),
            (
                "configured ceilings survive the zeroing",
                [
                    self.project(
                        "shadow",
                        ceiling=0,
                        resources={"weight": 1, "cpu_ceiling_m": 100},
                    )
                ],
                4,
                {
                    "shadow": {
                        **nothing,
                        "cpu_ceiling_m": 100,
                    }
                },
            ),
            (
                "a ceiling of 0 with no resources table reserves nothing",
                [self.project("shadow", ceiling=0)],
                4,
                {"shadow": dict(nothing)},
            ),
            (
                "zero slots exclude an uncapped project",
                [self.project("web", resources={"weight": 1})],
                0,
                {"web": dict(nothing)},
            ),
            (
                "zero slots exclude a capped project",
                [self.project("web", ceiling=2, resources={"weight": 1})],
                0,
                {"web": dict(nothing)},
            ),
        ]
        for desc, found, total_cap, expected in cases:
            with self.subTest(desc):
                self.assertEqual(projects.budget_shares(found, total_cap=total_cap), expected)

    def test_a_ceiling_raised_from_0_to_1_restores_the_share(self):
        table = {"weight": 1, "cpu_floor_m": 500}
        paused = projects.budget_shares(
            [self.project("web", ceiling=0, resources=dict(table))], total_cap=4
        )
        self.assertEqual(paused["web"]["weight"], 0)
        self.assertEqual(paused["web"]["cpu_floor_m"], 0)
        resumed = projects.budget_shares(
            [self.project("web", ceiling=1, resources=dict(table))], total_cap=4
        )
        self.assertEqual(resumed, {"web": table})


class CheckTest(HostCase):
    def test_a_missing_registry_is_usable(self):
        self.assertEqual(projects.check(), [])

    def test_a_clean_registry_has_no_problems(self):
        self.write_host(3)
        self.write_project("project-a", ceiling=3, floor=1)
        self.assertEqual(projects.check(), [])

    def test_a_ceiling_above_the_host_total_is_reported(self):
        self.write_host(3)
        self.write_project("project-a", ceiling=5)
        self.assertEqual(projects.check(), ["project project-a asks ceiling 5, host allows 3"])

    def test_a_bad_file_is_reported(self):
        path = self.write_project("project-a", raw="not toml = [")
        self.assertEqual(len(projects.check()), 1)
        self.assertIn(path, projects.check()[0])


class PolicySourcesTest(HostCase):
    def write_ops_policy(self, name, text="def eligible(rows, *, now):\n    return []\n"):
        root = self.roots[name]
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, "blue_policy.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_resolving_entries_report_project_entry_and_file(self):
        expected_a = self.write_ops_policy("project-a")
        expected_b = self.write_ops_policy("project-b")
        self.write_project("project-a", eligibility="blue_policy:eligible")
        self.write_project("project-b", eligibility="blue_policy:eligible")
        try:
            self.assertEqual(
                projects.policy_sources(),
                [
                    ("project-a", "blue_policy:eligible", expected_a),
                    ("project-b", "blue_policy:eligible", expected_b),
                ],
            )
        finally:
            sys.modules.pop("blue_policy", None)

    def test_projects_without_an_entry_and_broken_entries_are_skipped(self):
        self.write_project("project-a")
        self.write_project(
            "project-b",
            eligibility="missing_policy_xyz:eligible",
        )
        self.assertEqual(projects.policy_sources(), [])


class CheckAndSourcesTest(HostCase):
    def write_ops_policy(self, name, text="def eligible(rows, *, now):\n    return []\n"):
        root = self.roots[name]
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, "blue_policy.py")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
        return path

    def test_one_pass_reports_problems_and_sources_together(self):
        expected_a = self.write_ops_policy("project-a")
        expected_b = self.write_ops_policy("project-b")
        self.write_project("project-a", eligibility="blue_policy:eligible")
        self.write_project("project-b", eligibility="blue_policy:eligible")
        try:
            problems, sources = projects.check_and_sources()
            self.assertEqual(problems, [])
            self.assertEqual(
                sources,
                [
                    ("project-a", "blue_policy:eligible", expected_a),
                    ("project-b", "blue_policy:eligible", expected_b),
                ],
            )
        finally:
            sys.modules.pop("blue_policy", None)

    def test_one_pass_reports_problems_without_sources(self):
        self.write_project("project-a")
        self.write_project(
            "project-b",
            eligibility="missing_policy_xyz:eligible",
        )
        problems, sources = projects.check_and_sources()
        self.assertEqual(len(problems), 1)
        self.assertIn("project-b", problems[0])
        self.assertEqual(sources, [])


class AdmitAcrossProjectsTest(HostCase):
    def setUp(self):
        super().setUp()
        self.make_root("project-a", cap=3)
        self.make_root("project-b", cap=1)
        self.write_host(3)
        self.write_project("project-a", ceiling=3)
        self.write_project("project-b", ceiling=1, floor=1)

    def test_the_total_filled_by_one_project_leaves_the_other_its_floor(self):
        self.add_units("project-a-agent-", 1, 2, 3)
        launch.admit(
            self.target("project-b"),
            9,
            list_fn=self.list_fn,
            usage=roomy,
            host_ledger_fn=lambda: {},
        )

    def test_beyond_the_floor_nothing_more_is_admitted(self):
        self.add_units("project-a-agent-", 1, 2, 3)
        self.add_units("project-b-agent-", 4)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-b"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertEqual(ctx.exception.exit_code, 75)
        self.assertIn("ceiling", str(ctx.exception))

    def test_a_project_at_its_ceiling_is_refused(self):
        self.add_units("project-a-agent-", 1, 2, 3)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-a"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("project-a at 3 of 3 ceiling", str(ctx.exception))

    def test_two_projects_units_count_into_one_total(self):
        self.add_units("project-a-agent-", 1, 2)
        self.add_units("project-b-agent-", 3)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-a"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("host full (3 of 3)", str(ctx.exception))

    def test_a_registry_ticket_counts_for_its_named_project(self):
        registry.register(
            "worker-1", "omp", ticket=registry.make_ticket("lib", 7, project="project-b")
        )
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-b"),
                8,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("project-b at 1 of 1 ceiling", str(ctx.exception))

    def test_an_unnamed_registry_ticket_counts_for_the_launching_project(self):
        registry.register("worker-1", "omp", ticket=registry.make_ticket("lib", 7))
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-b"),
                8,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("project-b at 1 of 1 ceiling", str(ctx.exception))
        launch.admit(
            self.target("project-a"),
            5,
            list_fn=self.list_fn,
            usage=roomy,
            host_ledger_fn=lambda: {},
        )

    def test_a_foreign_registry_ticket_is_one_slot_not_two(self):
        self.write_project("project-a", ceiling=1)
        registry.register(
            "worker-1", "omp", ticket=registry.make_ticket("lib", 7, project="project-b")
        )
        launch.admit(
            self.target("project-a"),
            5,
            list_fn=self.list_fn,
            usage=roomy,
            host_ledger_fn=lambda: {},
        )

    def test_a_stale_holder_does_not_steal_a_tickets_attribution(self):
        old = time.time() - 10_000
        registry.register(
            "worker-old",
            "omp",
            ticket=registry.make_ticket("lib", 7, project="project-a"),
            now=old,
        )
        registry.register(
            "worker-new", "omp", ticket=registry.make_ticket("lib", 7, project="project-b")
        )
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-b"),
                8,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("project-b at 1 of 1 ceiling", str(ctx.exception))

    def test_floors_above_the_total_are_rejected(self):
        self.write_project("project-a", ceiling=3, floor=2)
        self.write_project("project-b", ceiling=2, floor=2)
        with self.assertRaises(admission.LimitsError) as ctx:
            launch.admit(
                self.target("project-a"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_a_live_ticket_is_still_already_live_before_admission(self):
        self.add_units("project-a-agent-", 1, 2, 3)
        with self.assertRaises(units.UnitExists) as ctx:
            launch.admit(
                self.target("project-a"),
                2,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertEqual(ctx.exception.exit_code, 2)

    def test_a_differing_agents_cap_is_noted_not_an_error(self):
        self.make_root("project-a", cap=2)
        self.add_units("project-a-agent-", 1, 2, 3)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-a"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertIn("agents.cap 2", str(ctx.exception))
        self.assertIn("the ceiling wins", str(ctx.exception))

    def test_a_matching_agents_cap_carries_no_note(self):
        self.add_units("project-a-agent-", 1, 2, 3)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-a"),
                9,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertNotIn("agents.cap", str(ctx.exception))


class AdmitWithoutRegistrationTest(HostCase):
    def test_the_cap_stays_the_agents_cap(self):
        self.make_root("project-a", cap=2)
        launch.admit(
            self.target("project-a"),
            5,
            list_fn=self.list_fn,
            usage=roomy,
            host_ledger_fn=lambda: {},
        )
        self.add_units("korapy-agent-", 6, 7)
        with self.assertRaises(launch.CapFull) as ctx:
            launch.admit(
                self.target("project-a"),
                5,
                list_fn=self.list_fn,
                usage=roomy,
                host_ledger_fn=lambda: {},
            )
        self.assertEqual(ctx.exception.exit_code, 75)
        self.assertIn("at 2 of 2 ceiling", str(ctx.exception))


class ProjectsVerbTest(HostCase):
    def run_projects(self, *argv):
        out = io.StringIO()
        with redirect_stdout(out):
            with mock.patch.object(units, "list_units", self.list_fn):
                code = cli.main(["projects", *argv])
        return code, out.getvalue()

    def test_projects_lists_live_counts(self):
        self.make_root("project-a")
        self.make_root("project-b")
        self.write_project("project-a", ceiling=3)
        self.write_project("project-b")
        self.add_units("project-a-agent-", 1)
        registry.register(
            "worker-1", "omp", ticket=registry.make_ticket("lib", 7, project="project-b")
        )
        code, out = self.run_projects()
        self.assertEqual(code, 0)
        self.assertIn("project-a", out)
        self.assertIn("live=1", out)
        self.assertIn("project-b", out)
        self.assertIn("prefix=project-b-agent-", out)

    def test_projects_json_is_a_stable_document(self):
        self.make_root("project-a")
        self.write_project("project-a", ceiling=3, floor=1)
        self.add_units("project-a-agent-", 1)
        code, out = self.run_projects("--json")
        self.assertEqual(code, 0)
        (row,) = json.loads(out)["projects"]
        self.assertEqual(
            row,
            {
                "ceiling": 3,
                "floor": 1,
                "live": 1,
                "name": "project-a",
                "root": self.roots["project-a"],
                "unit_prefix": "project-a-agent-",
            },
        )

    def test_projects_json_marks_a_missing_ceiling(self):
        self.make_root("project-a")
        self.write_project("project-a")
        code, out = self.run_projects("--json")
        self.assertEqual(code, 0)
        (row,) = json.loads(out)["projects"]
        self.assertIsNone(row["ceiling"])
        self.assertEqual(row["live"], 0)

    def test_a_bad_registration_is_exit_4(self):
        self.write_project("project-a", raw="not toml = [")
        with mock.patch.object(units, "list_units", self.list_fn):
            self.assertEqual(cli.main(["projects"]), 4)
            self.assertEqual(cli.main(["projects", "--json"]), 4)


class ShareRowsTest(unittest.TestCase):
    """Configured and effective fleet shares as percentages (pure).

    Both read from the registration weights; neither touches the disk,
    the clock or the ledger. The effective share zeroes a project
    that can start no agent (a ceiling of 0, or a host total of 0),
    so the share binds the busy host while an idle one shares
    nothing.
    """

    def project(self, name, weight=None, ceiling=None):
        resources = None if weight is None else {"weight": weight}
        return projects.Project(
            name=name,
            unit_prefix=f"{name}-",
            root=f"/srv/ops/{name}",
            ceiling=ceiling,
            resources=resources,
        )

    def test_equal_defaults_split_evenly(self):
        rows = projects.share_rows(
            [self.project("project-a"), self.project("project-b")], total_cap=4
        )
        self.assertEqual(
            rows,
            [
                {
                    "name": "project-a",
                    "weight": 1,
                    "configured": 50.0,
                    "effective": 50.0,
                    "ceiling": None,
                },
                {
                    "name": "project-b",
                    "weight": 1,
                    "configured": 50.0,
                    "effective": 50.0,
                    "ceiling": None,
                },
            ],
        )

    def test_weights_read_as_percentages(self):
        rows = projects.share_rows(
            [self.project("project-a", weight=80), self.project("project-b", weight=20)],
            total_cap=4,
        )
        self.assertEqual([row["configured"] for row in rows], [80.0, 20.0])
        self.assertEqual([row["effective"] for row in rows], [80.0, 20.0])
        self.assertEqual([row["weight"] for row in rows], [80, 20])

    def test_a_ceiling_of_0_keeps_its_configured_share_but_loses_its_effective_one(self):
        rows = projects.share_rows(
            [
                self.project("project-a", weight=80),
                self.project("project-b", weight=20, ceiling=0),
            ],
            total_cap=4,
        )
        by_name = {row["name"]: row for row in rows}
        self.assertEqual(by_name["project-b"]["configured"], 20.0)
        self.assertEqual(by_name["project-b"]["effective"], 0.0)
        self.assertEqual(by_name["project-a"]["effective"], 100.0)

    def test_zero_slots_leave_no_effective_share(self):
        rows = projects.share_rows(
            [self.project("project-a", weight=80), self.project("project-b", weight=20)],
            total_cap=0,
        )
        self.assertEqual([row["configured"] for row in rows], [80.0, 20.0])
        self.assertEqual([row["effective"] for row in rows], [None, None])

    def test_all_zero_weights_leave_no_share_at_all(self):
        rows = projects.share_rows(
            [self.project("project-a", weight=0), self.project("project-b", weight=0)],
            total_cap=4,
        )
        self.assertEqual([row["configured"] for row in rows], [None, None])
        self.assertEqual([row["effective"] for row in rows], [None, None])

    def test_rows_carry_the_ceiling_and_sort_by_name(self):
        rows = projects.share_rows(
            [self.project("project-b", ceiling=3), self.project("project-a")], total_cap=4
        )
        self.assertEqual([row["name"] for row in rows], ["project-a", "project-b"])
        self.assertEqual([row["ceiling"] for row in rows], [None, 3])

    def test_no_registered_project_is_an_empty_table(self):
        self.assertEqual(projects.share_rows([], total_cap=4), [])

    def test_fractions_format_to_one_decimal(self):
        rows = projects.share_rows(
            [self.project("project-a", weight=1), self.project("project-b", weight=2)],
            total_cap=4,
        )
        self.assertEqual([row["configured"] for row in rows], [1 / 3 * 100, 2 / 3 * 100])
        self.assertEqual(
            [projects.format_share(row["configured"]) for row in rows], ["33.3%", "66.7%"]
        )
        self.assertEqual(projects.format_share(None), "unknown")


class SetWeightsTest(HostCase):
    def weight_of(self, name):
        (found,) = [entry for entry in projects.load_all() if entry.name == name]
        return (found.resources or {}).get("weight", 1)

    def test_percentages_that_sum_to_100_are_kept(self):
        self.write_project("project-a")
        self.write_project("project-b")
        changed = projects.set_weights({"project-a": 80, "project-b": 20})
        self.assertEqual(self.weight_of("project-a"), 80)
        self.assertEqual(self.weight_of("project-b"), 20)
        self.assertEqual(
            changed,
            [
                {"name": "project-a", "old": 50.0, "new": 80.0},
                {"name": "project-b", "old": 50.0, "new": 20.0},
            ],
        )

    def test_positive_numbers_are_normalised_to_100(self):
        self.write_project("project-a")
        self.write_project("project-b")
        projects.set_weights({"project-a": 4, "project-b": 1})
        self.assertEqual(self.weight_of("project-a"), 80.0)
        self.assertEqual(self.weight_of("project-b"), 20.0)

    def test_a_partial_set_names_what_is_missing_and_writes_nothing(self):
        self.write_project("project-a")
        self.write_project("project-b")
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.set_weights({"project-a": 80})
        self.assertIn("project-b", str(ctx.exception))
        self.assertEqual(self.weight_of("project-a"), 1)
        self.assertEqual(self.weight_of("project-b"), 1)

    def test_floors_ceilings_and_eligibility_survive(self):
        self.make_root("project-a")
        self.make_root("project-b")
        self.write_project(
            "project-a",
            raw='name = "project-a"\nunit_prefix = "project-a-agent"\n'
            'root = "%s"\nfloor = 1\nceiling = 3\neligibility = "blue:eligible"\n'
            "[resources]\nweight = 1\ncpu_floor_m = 500\nmemory_ceiling_mb = 1024\n"
            % self.roots["project-a"],
        )
        self.write_project("project-b")
        projects.set_weights({"project-a": 70, "project-b": 30})
        by_name = {entry.name: entry for entry in projects.load_all()}
        self.assertEqual((by_name["project-a"].floor, by_name["project-a"].ceiling), (1, 3))
        self.assertEqual(by_name["project-a"].eligibility, "blue:eligible")
        self.assertEqual(
            by_name["project-a"].resources,
            {
                "weight": 70,
                "cpu_floor_m": 500,
                "memory_floor_mb": 0,
                "pids_floor": 0,
                "cpu_ceiling_m": None,
                "memory_ceiling_mb": 1024,
                "pids_ceiling": None,
            },
        )
        self.assertEqual(
            by_name["project-b"].resources,
            {
                "weight": 30,
                "cpu_floor_m": 0,
                "memory_floor_mb": 0,
                "pids_floor": 0,
                "cpu_ceiling_m": None,
                "memory_ceiling_mb": None,
                "pids_ceiling": None,
            },
        )

    def test_an_unknown_project_names_itself_and_writes_nothing(self):
        self.write_project("project-a")
        before = self.weight_of("project-a")
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.set_weights({"project-nope": 80})
        self.assertIn("project-nope", str(ctx.exception))
        self.assertEqual(self.weight_of("project-a"), before)

    def test_an_all_zero_set_is_refused(self):
        self.write_project("project-a")
        self.write_project("project-b")
        with self.assertRaises(projects.ProjectsError) as ctx:
            projects.set_weights({"project-a": 0, "project-b": 0})
        self.assertIn("zero", str(ctx.exception))
        self.assertEqual(self.weight_of("project-a"), 1)

    def test_a_single_zero_weight_is_floor_only(self):
        self.write_project("project-a")
        self.write_project("project-b")
        changed = projects.set_weights({"project-a": 0, "project-b": 100})
        self.assertEqual(self.weight_of("project-a"), 0)
        self.assertEqual(self.weight_of("project-b"), 100)
        self.assertEqual(
            changed,
            [
                {"name": "project-a", "old": 50.0, "new": 0.0},
                {"name": "project-b", "old": 50.0, "new": 100.0},
            ],
        )

    def test_bad_numbers_are_refused(self):
        self.write_project("project-a")
        for bad in ("80", float("nan"), float("inf"), -1, True):
            with self.subTest(bad=bad):
                with self.assertRaises(projects.ProjectsError):
                    projects.set_weights({"project-a": bad})  # ty: ignore[invalid-argument-type]
        self.assertEqual(self.weight_of("project-a"), 1)

    def test_an_empty_change_is_refused(self):
        self.write_project("project-a")
        with self.assertRaises(projects.ProjectsError):
            projects.set_weights({})

    def test_a_weight_error_is_a_configuration_error(self):
        self.write_project("project-a")
        try:
            projects.set_weights({"project-nope": 1})
        except projects.ProjectsError as err:
            self.assertEqual(err.exit_code, 4)
        else:  # pragma: no cover - the raise above always fires
            self.fail("set_weights did not refuse an unknown project")

    def test_an_unwritable_target_writes_nothing(self):
        self.write_project("project-a")
        self.write_project("project-b")
        with mock.patch.object(paths, "atomic_write_text") as writer:
            with mock.patch.object(os, "access", return_value=False):
                with self.assertRaises(projects.ProjectsError) as ctx:
                    projects.set_weights({"project-a": 80, "project-b": 20})
        self.assertIn("project-a", str(ctx.exception))
        writer.assert_not_called()
        self.assertEqual(self.weight_of("project-a"), 1)
        self.assertEqual(self.weight_of("project-b"), 1)

    def test_a_mid_set_write_failure_names_the_file(self):
        self.write_project("project-a")
        self.write_project("project-b")
        real = paths.atomic_write_text
        calls = []

        def flaky(path, text):
            calls.append(path)
            if len(calls) > 1:
                raise OSError("disk full")
            return real(path, text)

        with mock.patch.object(paths, "atomic_write_text", side_effect=flaky):
            with self.assertRaises(projects.ProjectsError) as ctx:
                projects.set_weights({"project-a": 80, "project-b": 20})
        self.assertIn("project-b", str(ctx.exception))
        # The same set converges once the write works again.
        changed = projects.set_weights({"project-a": 80, "project-b": 20})
        self.assertEqual([row["name"] for row in changed], ["project-a", "project-b"])
        self.assertEqual(self.weight_of("project-a"), 80)
        self.assertEqual(self.weight_of("project-b"), 20)


class ProjectsShareVerbTest(HostCase):
    def run_projects(self, *argv):
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out):
            with mock.patch.object(units, "list_units", self.list_fn):
                with mock.patch.object(sys, "stderr", err):
                    code = cli.main(["projects", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_share_shows_configured_effective_live_and_ceiling(self):
        self.make_root("project-a")
        self.make_root("project-b")
        self.write_project("project-a", ceiling=3)
        self.write_project("project-b")
        self.add_units("project-a-agent-", 1)
        code, out, _ = self.run_projects("share")
        self.assertEqual(code, 0)
        self.assertIn("project-a", out)
        self.assertIn("configured=50%", out)
        self.assertIn("effective=50%", out)
        self.assertIn("live=1", out)
        self.assertIn("ceiling=3", out)
        self.assertIn("ceiling=none", out)

    def test_share_json_is_a_stable_document(self):
        self.make_root("project-a")
        self.write_project("project-a", ceiling=3)
        self.add_units("project-a-agent-", 1)
        code, out, _ = self.run_projects("share", "--json")
        self.assertEqual(code, 0)
        (row,) = json.loads(out)["shares"]
        self.assertEqual(
            row,
            {
                "ceiling": 3,
                "configured": 100.0,
                "effective": 100.0,
                "live": 1,
                "name": "project-a",
                "weight": 1,
            },
        )

    def test_share_json_shows_configured_and_effective(self):
        self.write_project("project-a")
        self.write_project("project-b")
        code, out, _ = self.run_projects("share", "--json")
        self.assertEqual(code, 0)
        rows = {row["name"]: row for row in json.loads(out)["shares"]}
        self.assertEqual(rows["project-a"]["configured"], 50.0)
        self.assertEqual(rows["project-a"]["effective"], 50.0)

    def test_zero_slots_read_an_unknown_effective_share(self):
        self.write_host(0)
        self.write_project("project-a")
        self.write_project("project-b")
        code, out, _ = self.run_projects("share", "--json")
        self.assertEqual(code, 0)
        rows = {row["name"]: row for row in json.loads(out)["shares"]}
        self.assertEqual(rows["project-a"]["configured"], 50.0)
        self.assertIsNone(rows["project-a"]["effective"])
        code, text, _ = self.run_projects("share")
        self.assertEqual(code, 0)
        self.assertIn("configured=50% effective=unknown", text)

    def test_share_sets_weights_and_reports_old_and_new(self):
        self.write_project("project-a")
        self.write_project("project-b")
        code, out, _ = self.run_projects("share", "project-a=80", "project-b=20")
        self.assertEqual(code, 0)
        self.assertIn("project-a: 50% -> 80%", out)
        self.assertIn("project-b: 50% -> 20%", out)
        code, out, _ = self.run_projects("share")
        self.assertEqual(code, 0)
        self.assertIn("configured=80%", out)
        self.assertIn("configured=20%", out)

    def test_share_set_marks_changed_rows_in_json(self):
        self.write_project("project-a")
        self.write_project("project-b")
        code, out, _ = self.run_projects("share", "--json", "project-a=3", "project-b=1")
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(
            doc["changed"],
            [
                {"name": "project-a", "new": 75.0, "old": 50.0},
                {"name": "project-b", "new": 25.0, "old": 50.0},
            ],
        )
        rows = {row["name"]: row for row in doc["shares"]}
        self.assertEqual(rows["project-a"]["configured"], 75.0)

    def test_share_set_refuses_an_unknown_project(self):
        self.write_project("project-a")
        code, _, err = self.run_projects("share", "project-nope=80")
        self.assertEqual(code, 4)
        self.assertIn("project-nope", err)

    def test_share_set_refuses_an_all_zero_set(self):
        self.write_project("project-a")
        code, _, err = self.run_projects("share", "project-a=0")
        self.assertEqual(code, 4)
        self.assertIn("zero", err)

    def test_share_set_refuses_a_partial_set(self):
        self.write_project("project-a")
        self.write_project("project-b")
        code, _, err = self.run_projects("share", "project-a=80")
        self.assertEqual(code, 4)
        self.assertIn("project-b", err)

    def test_share_set_refuses_a_repeated_project(self):
        self.write_project("project-a")
        self.write_project("project-b")
        code, _, err = self.run_projects("share", "project-a=80", "project-a=10", "project-b=20")
        self.assertEqual(code, 4)
        self.assertIn("project-a", err)
        weights = {
            entry.name: (entry.resources or {}).get("weight", 1) for entry in projects.load_all()
        }
        self.assertEqual(weights, {"project-a": 1, "project-b": 1})

    def test_share_show_reports_host_unreachable_as_exit_3(self):
        self.write_project("project-a")

        def _down(prefix):
            raise units.Unreachable("cannot list units: refused")

        self.list_fn = _down
        code, _, err = self.run_projects("share")
        self.assertEqual(code, 3)
        self.assertIn("refused", err)

    def test_share_set_reports_host_unreachable_as_exit_3(self):
        self.write_project("project-a")
        self.write_project("project-b")

        def _down(prefix):
            raise units.Unreachable("cannot list units: refused")

        self.list_fn = _down
        code, _, err = self.run_projects("share", "--json", "project-a=80", "project-b=20")
        self.assertEqual(code, 3)
        self.assertIn("refused", err)

    def test_share_refuses_words_and_bad_values(self):
        self.write_project("project-a")
        for argv in (
            ("bogus",),
            ("share", "project-a"),
            ("share", "project-a="),
            ("share", "project-a=nope"),
            ("share", "project-a=-1"),
        ):
            with self.subTest(argv=argv):
                code, _, _ = self.run_projects(*argv)
                self.assertEqual(code, 4)

    def test_a_plain_listing_is_unchanged(self):
        self.make_root("project-a")
        self.write_project("project-a", ceiling=3)
        self.add_units("project-a-agent-", 1)
        code, out, _ = self.run_projects()
        self.assertEqual(code, 0)
        self.assertIn("floor=0 ceiling=3 live=1", out)
        self.assertNotIn("configured=", out)


class ProjectModesTest(unittest.TestCase):
    """Per-project tracker mode for the Tickets swim lanes.

    The mode is the resolved `tracker.variant` across the project's
    entries: any board entry puts the lane in board mode, all labels
    reads "labels", and no readable entry reads None so the lane
    shows counts only. Tests inject the per-root read; production
    resolves through `settings.load`, the one layered resolution.
    """

    def project(self, name, root):
        return projects.Project(name=name, unit_prefix=name + "-", root=root)

    def modes(self, entries, registered=None):
        def variants_of(root):
            if root == "bad-root":
                raise settings.SettingsError("bad-root: broken")
            return list(entries.get(root, []))

        if registered is None:
            registered = [self.project("proj-a", "root-a")]
        return projects.project_modes(registered, variants_of=variants_of)

    def test_all_labels_reads_labels(self):
        self.assertEqual(self.modes({"root-a": ["labels", "labels"]}), {"proj-a": "labels"})

    def test_any_board_entry_reads_board(self):
        self.assertEqual(self.modes({"root-a": ["labels", "board"]}), {"proj-a": "board"})

    def test_no_entries_reads_none(self):
        self.assertEqual(self.modes({}), {"proj-a": None})

    def test_broken_project_file_reads_none(self):
        modes = self.modes({}, registered=[self.project("proj-a", "bad-root")])
        self.assertEqual(modes, {"proj-a": None})

    def test_unknown_variant_reads_as_unreadable(self):
        self.assertEqual(self.modes({"root-a": ["banana"]}), {"proj-a": None})

    def test_modes_cover_every_registered_project(self):
        modes = self.modes(
            {"root-a": ["labels"], "root-b": ["board"]},
            registered=[
                self.project("proj-a", "root-a"),
                self.project("proj-b", "root-b"),
            ],
        )
        self.assertEqual(modes, {"proj-a": "labels", "proj-b": "board"})

    def test_entry_variants_skip_an_unreadable_entry(self):
        with (
            mock.patch.object(settings, "repo_names", return_value=["a", "b"]),
            mock.patch.object(
                settings,
                "load",
                side_effect=[
                    {"tracker.variant": "labels"},
                    settings.SettingsError("bad entry"),
                ],
            ),
        ):
            self.assertEqual(projects._project_variants("root"), ["labels"])

    def test_entry_variants_empty_without_entries(self):
        with mock.patch.object(settings, "repo_names", return_value=[]):
            self.assertEqual(projects._project_variants("root"), [])


class TomlQuotingAgreementTest(unittest.TestCase):
    """Registration strings quote the way `settings.toml_scalar` writes them.

    The quoting is one shared fact: the registration file renders
    through the shared scalar writer, so this test pins the file's
    name line to agreeing with it on every awkward string.
    """

    def test_string_quoting_agrees_with_the_shared_writer(self):
        for text in (
            "",
            "project-a",
            "with space",
            'quote " inside',
            "back\\slash",
            "tab\there",
            "newline\nhere",
            "uni→code",
        ):
            with self.subTest(text=text):
                project = projects.Project(
                    name=text, unit_prefix="project-a-agent-", root="/tmp/ops"
                )
                line = projects._registration_text(project).splitlines()[0]
                self.assertEqual(line, f"name = {settings.toml_scalar(text)}")


if __name__ == "__main__":
    unittest.main()
