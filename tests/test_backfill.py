"""The drive backfill: release held low tickets into leftover slots.

The loop holds low-priority review findings with the hold label so a
burst of them cannot collide; when release room remains after the
pass's proceeding rows take their slots, the backfill releases a
bounded few per pass through the tracker interface. Fakes only: no
tracker, no store, no network.
"""

import hashlib
import io
import os
import tempfile
import unittest
from typing import Any
from unittest import mock

from korapy import admission, backfill, board, doctor, drive, paths, projects, settings, why
from korapy import tracker as iface
from tests.test_tracker import FakeTracker, reading


def held(number, **over):
    """One held low-priority candidate with sane defaults."""
    params: dict[str, Any] = {
        "project": "acme",
        "repo": "acme/app",
        "number": number,
        "priority": "low",
        "labels": ("hold", "priority:low"),
        "areas": (),
        "title": f"Finding {number}",
        "body_hash": backfill.body_hash(f"body {number}"),
        "updated_at": float(1000 + number),
    }
    params.update(over)
    return backfill.HeldTicket(**params)


def config(**over):
    """One enabled backfill config with sane defaults."""
    params: dict[str, Any] = {
        "enabled": True,
        "min_free_slots": 1,
        "max_per_pass": 3,
        "max_per_day": 20,
        "classes": ("low",),
        "require_green": True,
    }
    params.update(over)
    return backfill.BackfillConfig(**params)


def base(**over):
    """One pick context with idle slots and no proceeding rows."""
    params: dict[str, Any] = {
        "free_slots": {"acme": 8},
        "proceeding": {},
        "branch_ok": {"acme/app": True},
        "claimed_areas": {"acme": set()},
        "used_today": 0,
    }
    params.update(over)
    return params


class SettingsTest(unittest.TestCase):
    def test_defaults_are_off_and_bounded(self):
        self.assertIs(settings.REGISTRY["drive.backfill.enabled"].default, False)
        self.assertEqual(settings.REGISTRY["drive.backfill.min_free_slots"].default, 1)
        self.assertEqual(settings.REGISTRY["drive.backfill.max_per_pass"].default, 3)
        self.assertEqual(settings.REGISTRY["drive.backfill.max_per_day"].default, 20)
        self.assertEqual(settings.REGISTRY["drive.backfill.classes"].default, "low")
        self.assertIs(
            settings.REGISTRY["drive.backfill.require_green_default_branch"].default, True
        )

    def test_classes_reject_unknown_ranks(self):
        with self.assertRaises(ValueError):
            backfill.parse_classes("low, urgent-ish")
        with self.assertRaises(ValueError):
            backfill.parse_classes("")


class ResolveConfigTest(unittest.TestCase):
    def resolved(self, host=None, project=None):
        """Settings built from the nested file shape, host then project."""
        return settings.resolve(host=host or {}, project=project or {}, env={})

    def backfill_table(self, **over):
        values = {
            "enabled": True,
            "min_free_slots": 1,
            "max_per_pass": 3,
            "max_per_day": 20,
            "classes": "low",
            "require_green_default_branch": True,
        }
        values.update(over)
        return {"drive": {"backfill": values}}

    def test_resolves_the_six_keys_from_the_host_layer(self):
        config = backfill.resolve_config(self.resolved(host=self.backfill_table()))
        self.assertEqual(
            config,
            backfill.BackfillConfig(
                enabled=True,
                min_free_slots=1,
                max_per_pass=3,
                max_per_day=20,
                classes=("low",),
                require_green=True,
            ),
        )

    def test_ops_layer_only_enables_the_backfill(self):
        """The incident shape: the key lives only in the ops root file."""
        config = backfill.resolve_config(
            self.resolved(project={"drive": {"backfill": {"enabled": True}}})
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.min_free_slots, 1)

    def test_ops_layer_wins_over_the_host_layer(self):
        config = backfill.resolve_config(
            self.resolved(
                host=self.backfill_table(enabled=False, max_per_pass=3),
                project=self.backfill_table(enabled=True, max_per_pass=7),
            )
        )
        self.assertTrue(config.enabled)
        self.assertEqual(config.max_per_pass, 7)

    def isolated(self, config_dir):
        """Settings env reading only the temp host config, never outside."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env["KORAPY_CONFIG"] = config_dir
        return mock.patch.dict(os.environ, env, clear=True)

    def test_passing_roots_loads_that_project(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-root-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = true\n")
            with open(os.path.join(config_dir, "config.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = false\n")
            with self.isolated(config_dir):
                config = backfill.resolve_config(root=ops)
        self.assertTrue(config.enabled)

    def test_root_path_resolves_without_settings_load(self):
        """The one resolver reads its snapshot, never a per-layer reload."""
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-once-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = true\n")
            with self.isolated(config_dir):
                with mock.patch.object(
                    backfill.settings, "load", side_effect=AssertionError("must not reload")
                ):
                    config = backfill.resolve_config(root=ops)
        self.assertTrue(config.enabled)

    def test_root_path_reads_the_project_file_once(self):
        """One pass never mixes tables from a concurrent edit."""
        calls = []
        real_read = settings.read_project

        def counting(root):
            calls.append(root)
            return real_read(root)

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-once-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\n\n[drive.backfill]\nenabled = true\n')
            with self.isolated(config_dir):
                with mock.patch.object(backfill.settings, "read_project", counting):
                    config = backfill.resolve_config(root=ops)
        self.assertTrue(config.enabled)
        self.assertEqual(calls, [ops])

    def test_concurrent_repo_key_add_reads_the_first_snapshot(self):
        """A save mid-pass cannot spuriously refuse on a repo-layer key."""
        clean = {
            "drive": {"backfill": {"enabled": True}},
            "repo": [{"name": "app"}],
        }
        dirty = {
            "drive": {"backfill": {"enabled": True}},
            "repo": [{"name": "app", "drive": {"backfill": {"enabled": True}}}],
        }
        reads = []

        def racing(root):
            reads.append(root)
            return clean if len(reads) == 1 else dirty

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-race-") as tmp:
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            with self.isolated(config_dir):
                with mock.patch.object(backfill.settings, "read_project", racing):
                    config = backfill.resolve_config(root=os.path.join(tmp, "ops"))
        self.assertTrue(config.enabled)

    def test_repo_scoped_settings_are_a_backfill_error(self):
        scoped = settings.resolve(
            host={},
            project={"repo": [{"name": "app", "drive": {"backfill": {"enabled": True}}}]},
            repo="app",
            env={},
        )
        with self.assertRaises(backfill.BackfillError) as ctx:
            backfill.resolve_config(scoped)
        self.assertIn("drive.backfill.enabled", str(ctx.exception))

    def test_key_set_matches_the_registered_settings(self):
        self.assertEqual(
            backfill.BACKFILL_KEYS,
            (
                "drive.backfill.enabled",
                "drive.backfill.min_free_slots",
                "drive.backfill.max_per_pass",
                "drive.backfill.max_per_day",
                "drive.backfill.classes",
                "drive.backfill.require_green_default_branch",
            ),
        )

    def test_bad_value_raises_backfill_error(self):
        mapping = {
            "drive.backfill.enabled": True,
            "drive.backfill.min_free_slots": 0,
            "drive.backfill.max_per_pass": 3,
            "drive.backfill.max_per_day": 20,
            "drive.backfill.classes": "low",
            "drive.backfill.require_green_default_branch": True,
        }
        with self.assertRaises(backfill.BackfillError):
            backfill.resolve_config(mapping)

    def test_resolved_and_root_together_are_refused(self):
        """Loaded settings beside a root would read the project twice."""
        with self.assertRaises(TypeError):
            backfill.resolve_config(self.resolved(), root="/tmp/ops")

    def test_missing_key_raises_backfill_error_not_key_error(self):
        with self.assertRaises(backfill.BackfillError):
            backfill.resolve_config({})

    def test_root_names_match_settings_load_names(self):
        """The resolver names the same files load reads: one path fact."""
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-names-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = true\n")
            with self.isolated(config_dir):
                seen = []
                real_resolve = settings.resolve

                def recording(*args, **kwargs):
                    seen.append((kwargs["host_name"], kwargs["project_name"]))
                    return real_resolve(*args, **kwargs)

                with mock.patch.object(settings, "resolve", recording):
                    backfill.resolve_config(root=ops)
                    backfill.settings.load(root=ops)
                expected = (settings.host_config_path(), settings.project_path(ops))
        self.assertTrue(seen)
        for names in seen:
            self.assertEqual(names, expected)

    def test_repo_entry_key_in_a_project_file_is_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-repo-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "app"\n\n[repo.drive.backfill]\nenabled = true\n')
            with open(os.path.join(config_dir, "config.toml"), "w", encoding="utf-8") as handle:
                handle.write("")
            env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
            env["KORAPY_CONFIG"] = config_dir
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(backfill.BackfillError) as ctx:
                    backfill.resolve_config(root=ops)
        message = str(ctx.exception)
        self.assertIn("'app'", message)
        self.assertIn("drive.backfill.enabled", message)


class ConfigForPassTest(unittest.TestCase):
    """The pass assembly resolves per driven project, then agrees or refuses."""

    def project(self, name, root):
        return projects.Project(name=name, unit_prefix=f"{name}-agent-", root=root)

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def isolated(self, config_dir):
        """Settings env reading only the temp host config, never outside."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env["KORAPY_CONFIG"] = config_dir
        return mock.patch.dict(os.environ, env, clear=True)

    def test_ops_only_setting_enables_the_pass_config(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-pass-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(os.path.join(ops, "korapy.toml"), "[drive.backfill]\nenabled = true\n")
            with self.isolated(config_dir):
                config, problem = drive.backfill_config_for_pass(
                    [self.project("p", ops)], {"p": ["owner/app"]}
                )
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)

    def test_disagreeing_projects_are_a_problem_naming_them(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-split-") as tmp:
            roots = []
            for name, enabled in (("a", "true"), ("b", "false")):
                ops = os.path.join(tmp, name)
                os.makedirs(ops)
                self.write(
                    os.path.join(ops, "korapy.toml"),
                    f"[drive.backfill]\nenabled = {enabled}\n",
                )
                roots.append(self.project(name, ops))
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            with self.isolated(config_dir):
                config, problem = drive.backfill_config_for_pass(
                    roots, {"a": ["owner/a"], "b": ["owner/b"]}
                )
        self.assertIsNone(config)
        self.assertIn("a", problem)
        self.assertIn("b", problem)

    def test_mislayered_repo_key_is_a_problem_naming_the_project(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-mis-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(
                os.path.join(ops, "korapy.toml"),
                '[[repo]]\nname = "app"\n\n[repo.drive.backfill]\nenabled = true\n',
            )
            with self.isolated(config_dir):
                config, problem = drive.backfill_config_for_pass(
                    [self.project("p", ops)], {"p": ["owner/app"]}
                )
        self.assertIsNone(config)
        self.assertIn("p", problem)
        self.assertIn("drive.backfill.enabled", problem)

    def test_undriven_projects_resolve_nothing(self):
        seen = []
        real_read = settings.read_project

        def recording(root):
            seen.append(root)
            return real_read(root)

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-idle-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(os.path.join(ops, "korapy.toml"), "[drive.backfill]\nenabled = true\n")
            with self.isolated(config_dir):
                with mock.patch.object(settings, "read_project", recording):
                    config, problem = drive.backfill_config_for_pass(
                        [self.project("p", ops), self.project("idle", "/nonexistent")],
                        {"p": ["owner/app"]},
                    )
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)
        self.assertEqual(seen, [ops])

    def test_no_driven_project_reads_the_host_layer(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-host-") as tmp:
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            self.write(
                os.path.join(config_dir, "config.toml"), "[drive.backfill]\nenabled = true\n"
            )
            with self.isolated(config_dir):
                config, problem = drive.backfill_config_for_pass([], {})
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)

    def test_given_host_settings_are_used_without_reloading(self):
        host = settings.resolve(host={"drive": {"backfill": {"enabled": True}}}, env={})
        with mock.patch.object(
            backfill.settings, "load", side_effect=AssertionError("must not load")
        ):
            config, problem = drive.backfill_config_for_pass([], {}, host)
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)

    def test_broken_host_value_with_no_driven_project_is_a_problem(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-broken-") as tmp:
            config_dir = os.path.join(tmp, "config")
            os.makedirs(config_dir)
            self.write(
                os.path.join(config_dir, "config.toml"),
                "[drive.backfill]\nmin_free_slots = 0\n",
            )
            with self.isolated(config_dir):
                config, problem = drive.backfill_config_for_pass([], {})
        self.assertIsNone(config)
        self.assertIn("min_free_slots", problem)

    def test_unusable_path_state_per_project_is_a_problem(self):
        """A PathError refuses with exit 4 like doctor, never tracebacks."""
        refusal = paths.PathError("KORAPY_CONFIG='relative' must be an absolute path")
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-path-") as tmp:
            ops = os.path.join(tmp, "ops")
            os.makedirs(ops)
            with mock.patch.object(backfill, "resolve_config", side_effect=refusal):
                config, problem = drive.backfill_config_for_pass(
                    [self.project("p", ops)], {"p": ["owner/app"]}
                )
        self.assertIsNone(config)
        self.assertIn("KORAPY_CONFIG", problem)

    def test_unusable_path_state_with_no_driven_project_is_a_problem(self):
        """The host-only clause refuses on PathError like the per-project one."""
        refusal = paths.PathError("KORAPY_CONFIG='relative' must be an absolute path")
        with mock.patch.object(backfill, "resolve_config", side_effect=refusal):
            config, problem = drive.backfill_config_for_pass([], {})
        self.assertIsNone(config)
        self.assertIn("KORAPY_CONFIG", problem)


class OneResolverAgreementTest(unittest.TestCase):
    """Pass, preview, why and doctor read the same layers.

    The host disables the backfill while the ops root enables it: any
    single caller regressed to one layer alone reports disabled here,
    the tripwire the incident was missing. The pass and its plan
    preview share `backfill_config_for_pass` (both drivehub branches
    call it); this pins the shared assembly plus why and doctor
    against the same files.
    """

    def test_all_callers_report_the_ops_setting(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-agree-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            day_path = os.path.join(tmp, "day.json")
            store_path = os.path.join(tmp, "board.sqlite")
            os.makedirs(ops)
            os.makedirs(config_dir)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = true\n")
            with open(os.path.join(config_dir, "config.toml"), "w", encoding="utf-8") as handle:
                handle.write("[drive.backfill]\nenabled = false\n")
            store = board.open_store(store_path)
            store.upsert_item(
                board.Item(
                    repo="owner/app",
                    number=13,
                    kind="issue",
                    title="Finding",
                    body="body 13",
                    state="open",
                    author="operator",
                    labels=["hold", "priority:low"],
                    priority="low",
                    assignees=[],
                    url="https://example.com/owner/app/13",
                    tracker_updated_at=1700000000.0,
                    fetched_at=1700000000.0,
                    extra={},
                ),
                operators=["operator"],
                now=1700000000.0,
            )
            project = projects.Project(name="p", unit_prefix="p-agent-", root=ops)
            seen = []
            real_load = settings.load

            def recording(**kwargs):
                seen.append(kwargs.get("root"))
                return real_load(**kwargs)

            env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
            env["KORAPY_CONFIG"] = config_dir
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch.object(settings, "load", recording):
                    config, problem = drive.backfill_config_for_pass(
                        [project], {"p": ["owner/app"]}
                    )
                    view = doctor.load_backfill_view(
                        roots=[ops], day_path=day_path, today="2026-12-03"
                    )
                    setup = why.Setup(
                        store=store,
                        registered=[project],
                        pairs=[],
                        inputs={"driven": {"p": ["owner/app"]}},
                    )
                    with (
                        mock.patch.object(
                            why.drive,
                            "backfill_ticket_context",
                            lambda **_: (
                                "p",
                                {"p": 3},
                                0,
                                {"owner/app": True},
                                {"p": set()},
                                "",
                                (1, {}),
                            ),
                        ),
                        mock.patch("korapy.doctor.load_journal_tail", lambda *a, **k: []),
                    ):
                        line = why._production_backfill(setup, ["owner/app"], 13, None)
            store.close()
        self.assertIsNone(problem)
        self.assertTrue(config.enabled)
        self.assertTrue(view["enabled"])
        self.assertEqual(line, "held: eligible for backfill, waiting for slot")
        # Every caller resolves from one snapshot, never a settings.load beside it.
        self.assertEqual(seen, [])


class EligibilityTest(unittest.TestCase):
    def test_eligible_low_ticket_passes(self):
        self.assertIsNone(
            backfill.ineligible_reason(held(7), config(), branch_ok={"acme/app": True})
        )

    def test_wrong_class_is_refused(self):
        ticket = held(7, priority="normal")
        reason = backfill.ineligible_reason(ticket, config(), branch_ok={"acme/app": True})
        self.assertIn("normal", reason or "")

    def test_blocked_labels_are_refused(self):
        for label in ("design", "security", "public-interface", "needs-decision"):
            with self.subTest(label=label):
                ticket = held(7, labels=("hold", "priority:low", label))
                reason = backfill.ineligible_reason(ticket, config(), branch_ok={"acme/app": True})
                self.assertIn(label, reason or "")

    def test_area_overlap_is_refused(self):
        ticket = held(7, areas=(("ci",),))
        ctx = base(claimed_areas={"acme": {("ci", "suite")}})
        reason = backfill.ineligible_reason(
            ticket, config(), branch_ok=ctx["branch_ok"], claimed_areas=ctx["claimed_areas"]["acme"]
        )
        self.assertIn("ci", reason or "")

    def test_a_limit_of_two_with_one_holder_releases(self):
        ticket = held(7, areas=(("ci",),))
        reason = backfill.ineligible_reason(
            ticket,
            config(),
            branch_ok={"acme/app": True},
            claimed_areas=[("ci",)],
            area_limits={"acme": (2, {}, "area:")},
        )
        self.assertIsNone(reason)

    def test_a_limit_of_two_with_two_holders_refuses(self):
        ticket = held(7, areas=(("ci",),))
        reason = backfill.ineligible_reason(
            ticket,
            config(),
            branch_ok={"acme/app": True},
            claimed_areas=[("ci",), ("ci",)],
            area_limits={"acme": (2, {}, "area:")},
        )
        self.assertEqual(
            reason,
            "area ci at limit 2 with 2 overlapping claimed or running areas, "
            "backfill releases nothing",
        )
        self.assertEqual(backfill.skip_category(reason or ""), "area-overlap")

    def test_an_override_of_one_holds_under_a_default_of_two(self):
        ticket = held(7, areas=(("ci",),))
        reason = backfill.ineligible_reason(
            ticket,
            config(),
            branch_ok={"acme/app": True},
            claimed_areas=[("ci",)],
            area_limits={"acme": (2, {"area:ci": 1}, "area:")},
        )
        self.assertEqual(reason, "area ci overlaps a claimed or running ticket's areas")

    def test_red_branch_is_refused(self):
        ctx = base(branch_ok={"acme/app": False})
        reason = backfill.ineligible_reason(held(7), config(), branch_ok=ctx["branch_ok"])
        self.assertIn("green", reason or "")

    def test_unreadable_branch_is_refused(self):
        ctx = base(branch_ok={})
        reason = backfill.ineligible_reason(held(7), config(), branch_ok=ctx["branch_ok"])
        self.assertIn("green", reason or "")

    def test_unknown_and_running_branches_fail_closed(self):
        for sentinel in (drive.BRANCH_UNKNOWN, drive.BRANCH_RUNNING):
            with self.subTest(sentinel=sentinel):
                reason = backfill.ineligible_reason(
                    held(7), config(), branch_ok={"acme/app": sentinel}
                )
                self.assertIn("unreadable", reason or "")


class PickTest(unittest.TestCase):
    def test_oldest_first(self):
        tickets = [held(9), held(7), held(8)]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [7, 8, 9])

    def test_each_area_releases_only_up_to_its_limit(self):
        tickets = [
            held(7, areas=(("ci",),), updated_at=1007.0),
            held(8, areas=(("ci", "suite"),), updated_at=1008.0),
            held(9, areas=(("docs",),), updated_at=1009.0),
        ]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [7, 9])
        self.assertEqual(len(found.skipped), 1)
        self.assertEqual(
            found.skipped[0][1],
            "area ci::suite at limit 1 with 1 overlapping claimed or released areas, "
            "backfill releases nothing",
        )

    def test_a_limit_of_two_releases_two_then_refuses_the_third(self):
        tickets = [
            held(7, areas=(("ci",),), updated_at=1007.0),
            held(8, areas=(("ci",),), updated_at=1008.0),
            held(9, areas=(("ci",),), updated_at=1009.0),
        ]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(claimed_areas={"acme": []}, area_limits={"acme": (2, {}, "area:")}),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8])
        self.assertEqual(len(found.skipped), 1)
        self.assertEqual(
            found.skipped[0][1],
            "area ci at limit 2 with 2 overlapping claimed or released areas, "
            "backfill releases nothing",
        )

    def test_a_limit_of_two_counts_a_live_holder_against_releases(self):
        tickets = [
            held(7, areas=(("ci",),), updated_at=1007.0),
            held(8, areas=(("ci",),), updated_at=1008.0),
        ]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(claimed_areas={"acme": [("ci",)]}, area_limits={"acme": (2, {}, "area:")}),
        )
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(len(found.skipped), 1)
        self.assertIn("at limit 2", found.skipped[0][1])

    def test_a_limit_of_two_refuses_on_two_live_holders(self):
        tickets = [held(7, areas=(("ci",),))]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(
                claimed_areas={"acme": [("ci",), ("ci",)]},
                area_limits={"acme": (2, {}, "area:")},
            ),
        )
        self.assertEqual(found.picked, ())
        self.assertEqual(len(found.skipped), 1)
        self.assertEqual(
            found.skipped[0][1],
            "area ci at limit 2 with 2 overlapping claimed or running areas, "
            "backfill releases nothing",
        )
        self.assertEqual(backfill.skip_category(found.skipped[0][1]), "area-overlap")
        counts = backfill.skip_counts(found)
        self.assertEqual(sum(counts.values()), len(found.skipped))

    def test_an_errored_project_stays_held(self):
        tickets = [held(7, areas=(("ci",),))]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(
                claimed_areas={"acme": []},
                area_limits={"acme": (2, {}, "area:")},
                area_errors={"acme": "drive.area_caps key 'other:ci' names no area"},
            ),
        )
        self.assertEqual(found.picked, ())
        self.assertEqual(len(found.skipped), 1)
        self.assertIn("area limits misconfigured", found.skipped[0][1])

    def test_max_per_pass_bounds_releases(self):
        tickets = [held(n) for n in (7, 8, 9, 10)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=2),
            **base(),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8])

    def test_daily_bound_exhausted_releases_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(used_today=20),
        )
        self.assertEqual(found.picked, ())
        self.assertTrue(any("daily" in reason for _, reason in found.skipped))

    def test_proceeding_rows_consume_slots_but_leave_the_remainder(self):
        tickets = [held(n) for n in (7, 8, 9, 10)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 5}, proceeding={"acme": 2}),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8, 9])
        self.assertEqual(len(found.skipped), 1)
        self.assertIn("no room", found.skipped[0][1])
        self.assertEqual(backfill.skip_category(found.skipped[0][1]), "no-room")

    def test_proceeding_rows_equal_to_the_free_slots_release_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 2}, proceeding={"acme": 2}),
        )
        self.assertEqual(found.picked, ())
        self.assertIn("no room", found.skipped[0][1])
        self.assertEqual(backfill.skip_category(found.skipped[0][1]), "no-room")

    def test_proceeding_rows_above_the_free_slots_release_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 1}, proceeding={"acme": 3}),
        )
        self.assertEqual(found.picked, ())
        self.assertIn("no room", found.skipped[0][1])
        self.assertIn("3 proceeding rows", found.skipped[0][1])

    def test_releases_consume_the_room(self):
        tickets = [held(n) for n in (7, 8, 9, 10)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=10),
            **base(free_slots={"acme": 2}),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8])
        self.assertEqual(len(found.skipped), 2)
        for _, reason in found.skipped:
            self.assertEqual(backfill.skip_category(reason), "no-room")

    def test_no_room_skip_names_earlier_releases_in_the_same_pass(self):
        tickets = [held(n) for n in (7, 8, 9, 10)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=10),
            **base(free_slots={"acme": 2}),
        )
        self.assertEqual([t.number for t in found.picked], [7, 8])
        self.assertEqual(len(found.skipped), 2)
        for _, reason in found.skipped:
            self.assertIn("minus 2 earlier releases", reason)
            self.assertEqual(backfill.skip_category(reason), "no-room")

    def test_no_room_skip_uses_the_singular_for_one_earlier_release(self):
        tickets = [held(n) for n in (7, 8)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=10),
            **base(free_slots={"acme": 1}),
        )
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(len(found.skipped), 1)
        self.assertIn("minus 1 earlier release,", found.skipped[0][1])
        self.assertNotIn("releases,", found.skipped[0][1])
        self.assertEqual(backfill.skip_category(found.skipped[0][1]), "no-room")

    def test_no_room_skip_omits_the_earlier_release_term_at_zero(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 2}, proceeding={"acme": 2}),
        )
        self.assertEqual(found.picked, ())
        self.assertNotIn("earlier release", found.skipped[0][1])
        self.assertEqual(backfill.skip_category(found.skipped[0][1]), "no-room")

    def test_no_room_skip_reason_names_the_same_term_as_earlier_text(self):
        tickets = [held(n) for n in (7, 8)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_pass=10),
            **base(free_slots={"acme": 1}),
        )
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(len(found.skipped), 1)
        self.assertIn(backfill._earlier_text(1), found.skipped[0][1])

    def test_no_free_slots_releases_nothing(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 0}),
        )
        self.assertEqual(found.picked, ())
        self.assertTrue(any("slot" in reason for _, reason in found.skipped))

    def test_duplicates_fold_and_report_once(self):
        first = held(7, title="Same finding", body_hash=backfill.body_hash("same"))
        second = held(8, title="Same finding", body_hash=backfill.body_hash("same"))
        third = held(9)
        tickets = [first, second, third]
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **base()
        )
        self.assertEqual([t.number for t in found.picked], [9])
        self.assertEqual(len(found.duplicate_groups), 1)
        group = found.duplicate_groups[0]
        self.assertEqual(group.key, ("Same finding", backfill.body_hash("same")))
        self.assertEqual(len(group.refs), 2)
        dup_skips = [reason for _, reason in found.skipped if "duplicate" in reason]
        self.assertEqual(len(dup_skips), 2)

    def test_duplicate_against_an_unheld_open_ticket(self):
        ticket = held(7, title="Shared", body_hash=backfill.body_hash("shared"))
        other = backfill.OpenTicket(
            repo="acme/app", number=21, title="Shared", body_hash=backfill.body_hash("shared")
        )
        found = backfill.pick(
            [ticket], [backfill.open_of(ticket), other], config=config(), **base()
        )
        self.assertEqual(found.picked, ())
        self.assertEqual(len(found.duplicate_groups), 1)

    def test_project_without_free_slots_keeps_other_projects(self):
        mine = held(7)
        other = held(8, project="other", repo="acme/other")
        tickets = [mine, other]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(
                free_slots={"acme": 0, "other": 2},
                branch_ok={"acme/app": True, "acme/other": True},
                claimed_areas={"acme": set(), "other": set()},
            ),
        )
        self.assertEqual([(t.project, t.number) for t in found.picked], [("other", 8)])


class FreeSlotsTest(unittest.TestCase):
    def test_free_slots_take_the_tighter_bound(self):
        self.assertEqual(
            backfill.free_slots(live_project=1, live_total=2, ceiling=4, total_cap=10), 3
        )
        self.assertEqual(
            backfill.free_slots(live_project=3, live_total=2, ceiling=4, total_cap=10), 1
        )

    def test_missing_ceiling_reads_the_host_bound(self):
        self.assertEqual(
            backfill.free_slots(live_project=1, live_total=9, ceiling=None, total_cap=10), 1
        )

    def test_full_host_reads_zero(self):
        self.assertEqual(
            backfill.free_slots(live_project=2, live_total=10, ceiling=4, total_cap=10), 0
        )


class ReleaseRoomTest(unittest.TestCase):
    def test_room_subtracts_proceeding_rows_from_free_slots(self):
        self.assertEqual(backfill.release_room(5, 2), 3)
        self.assertEqual(backfill.release_room(2, 2), 0)

    def test_bad_readings_count_as_no_slots(self):
        for have, taken, want in (
            (None, 2, -2),
            ("x", 2, -2),
            (True, 2, -2),
            (5, None, 5),
            (5, "x", 5),
            (5, True, 5),
            (5, -1, 5),
        ):
            with self.subTest(have=have, taken=taken):
                self.assertEqual(backfill.release_room(have, taken), want)

    def test_net_room_doc_names_the_skip_decision_not_the_reason(self):
        doc = " ".join((backfill.release_room_net.__doc__ or "").split())
        self.assertIn("no-room skip decision reads through it", doc)
        self.assertIn("`_earlier_text`", doc)
        self.assertNotIn("skip reason all", doc)


class ReleaseTest(unittest.TestCase):
    def test_release_comments_and_removes_the_hold(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        outcome = backfill.release(
            tracker, "acme/app", 7, hold_label="hold", free_slots=8, proceeding=0
        )
        self.assertEqual(outcome, "released")
        self.assertEqual(
            tracker.posted_comments[("acme/app", 7)],
            ["released by backfill with 8 release room (8 free slots minus 0 proceeding rows)"],
        )
        self.assertIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_release_comment_names_the_proceeding_rows(self):
        self.assertEqual(
            backfill.release_comment_text(5, 2),
            "released by backfill with 3 release room (5 free slots minus 2 proceeding rows)",
        )
        self.assertEqual(
            backfill.release_comment_text("bad", "worse"),
            "released by backfill with 0 release room (0 free slots minus 0 proceeding rows)",
        )

    def test_release_comment_subtracts_earlier_releases_in_the_same_pass(self):
        self.assertEqual(
            backfill.release_comment_text(5, 2, released_here=1),
            "released by backfill with 2 release room "
            "(5 free slots minus 2 proceeding rows minus 1 earlier release)",
        )
        self.assertEqual(
            backfill.release_comment_text(5, 2, released_here=2),
            "released by backfill with 1 release room "
            "(5 free slots minus 2 proceeding rows minus 2 earlier releases)",
        )
        self.assertEqual(
            backfill.release_comment_text(5, 2, released_here=9),
            "released by backfill with 0 release room "
            "(5 free slots minus 2 proceeding rows minus 9 earlier releases)",
        )

    def test_release_comment_omits_the_earlier_release_term_at_zero(self):
        self.assertEqual(
            backfill.release_comment_text(5, 2, released_here=0),
            "released by backfill with 3 release room (5 free slots minus 2 proceeding rows)",
        )
        self.assertEqual(
            backfill.release_comment_text(5, 2, released_here="bad"),
            "released by backfill with 3 release room (5 free slots minus 2 proceeding rows)",
        )

    def test_release_comment_counts_boolean_slots_as_none(self):
        self.assertEqual(
            backfill.release_comment_text(True, 2),
            "released by backfill with 0 release room (0 free slots minus 2 proceeding rows)",
        )

    def test_net_room_clamps_at_zero(self):
        self.assertEqual(backfill.release_room_net(5, 2), 3)
        self.assertEqual(backfill.release_room_net(5, 2, 1), 2)
        self.assertEqual(backfill.release_room_net(5, 2, 9), 0)
        self.assertEqual(backfill.release_room_net(2, 2, 1), 0)

    def test_net_room_treats_bad_readings_as_no_slots(self):
        self.assertEqual(backfill.release_room_net(None, 2, 1), 0)
        self.assertEqual(backfill.release_room_net(5, "x", "y"), 5)
        self.assertEqual(backfill.release_room_net(True, 2, True), 0)

    def test_release_posts_the_net_room_after_earlier_releases(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        outcome = backfill.release(
            tracker,
            "acme/app",
            7,
            hold_label="hold",
            free_slots=5,
            proceeding=2,
            released_here=1,
        )
        self.assertEqual(outcome, "released")
        self.assertEqual(
            tracker.posted_comments[("acme/app", 7)],
            [
                "released by backfill with 2 release room "
                "(5 free slots minus 2 proceeding rows minus 1 earlier release)"
            ],
        )

    def test_rerun_with_a_differently_numbered_comment_skips_the_post(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        tracker.comment_bodies[("acme/app", 7)] = [
            "released by backfill with 3 release room (5 free slots minus 2 proceeding rows)"
        ]
        outcome = backfill.release(
            tracker,
            "acme/app",
            7,
            hold_label="hold",
            free_slots=5,
            proceeding=2,
            released_here=1,
        )
        self.assertEqual(outcome, "released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_rerun_without_the_hold_is_a_noop(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["priority:low"])])
        outcome = backfill.release(
            tracker, "acme/app", 7, hold_label="hold", free_slots=8, proceeding=0
        )
        self.assertEqual(outcome, "already-released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertNotIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_rerun_with_the_comment_posted_skips_the_comment(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        tracker.comment_bodies[("acme/app", 7)] = [
            "released by backfill with 8 release room (8 free slots minus 0 proceeding rows)"
        ]
        outcome = backfill.release(
            tracker, "acme/app", 7, hold_label="hold", free_slots=8, proceeding=0
        )
        self.assertEqual(outcome, "released")
        self.assertNotIn(("acme/app", 7), tracker.posted_comments)
        self.assertIn(("remove_label", "acme/app", 7, "hold"), tracker.calls)

    def test_tracker_errors_propagate(self):
        tracker = FakeTracker(items=[reading(number=7, labels=["hold", "priority:low"])])
        tracker.comment_errors[("acme/app", 7)] = iface.TrackerError("boom")
        with self.assertRaises(iface.TrackerError):
            backfill.release(tracker, "acme/app", 7, hold_label="hold", free_slots=8, proceeding=0)


class WhyTest(unittest.TestCase):
    def test_eligible_line_waits_for_a_slot(self):
        self.assertEqual(
            backfill.why_line(held(7), config=config(), **base()),
            "held: eligible for backfill, waiting for slot",
        )

    def test_ineligible_line_names_the_reason(self):
        ticket = held(7, priority="normal")
        line = backfill.why_line(ticket, config=config(), **base())
        self.assertTrue(line.startswith("held: backfill not eligible:"))
        self.assertIn("normal", line or "")


class StaticWhyTest(unittest.TestCase):
    def test_eligible_line_needs_no_pass_context(self):
        self.assertEqual(
            backfill.static_why_line(held(7), config()),
            "held: eligible for backfill, waiting for slot",
        )

    def test_static_refusal_names_the_cause(self):
        ticket = held(7, priority="normal")
        line = backfill.static_why_line(ticket, config())
        self.assertTrue(line.startswith("held: backfill not eligible:"))
        self.assertIn("normal", line or "")

    def test_duplicate_is_a_static_refusal(self):
        ticket = held(7, title="Shared", body_hash=backfill.body_hash("shared"))
        line = backfill.static_why_line(
            ticket, config(), duplicate_keys={("Shared", backfill.body_hash("shared"))}
        )
        self.assertEqual(line, "held: backfill not eligible: duplicate of another open ticket")

    def test_unheld_ticket_reports_not_held(self):
        ticket = held(7, labels=("priority:low",))
        line = backfill.static_why_line(ticket, config())
        self.assertIn("not held", line)

    def test_per_ticket_hold_label_wins(self):
        ticket = held(7, labels=("paused", "priority:low"), hold="paused")
        self.assertIsNone(backfill.static_reason(ticket, config()))
        self.assertIsNone(backfill.static_reason(ticket, config(), hold_label="other"))
        missing = held(7, labels=("priority:low",), hold="paused")
        self.assertIn("'paused'", backfill.static_reason(missing, config()) or "")


class DoctorTest(unittest.TestCase):
    def test_duplicate_groups_count_distinct_keys_once(self):
        first = backfill.OpenTicket(
            repo="acme/app", number=7, title="Same", body_hash=backfill.body_hash("same")
        )
        second = backfill.OpenTicket(
            repo="acme/app", number=8, title="Same", body_hash=backfill.body_hash("same")
        )
        third = backfill.OpenTicket(
            repo="acme/app", number=9, title="Other", body_hash=backfill.body_hash("other")
        )
        groups = backfill.duplicate_groups([first, second, third])
        self.assertEqual(len(groups), 1)
        self.assertEqual(sorted(groups[0].refs), ["acme/app#7", "acme/app#8"])

    def test_no_duplicates_reads_empty(self):
        self.assertEqual(backfill.duplicate_groups([]), [])


class DayCountTest(unittest.TestCase):
    def test_used_count_roundtrips_per_day(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            self.assertEqual(backfill.read_used(path, "2026-12-03"), 0)
            backfill.record_release(path, "2026-12-03")
            backfill.record_release(path, "2026-12-03")
            self.assertEqual(backfill.read_used(path, "2026-12-03"), 2)
            self.assertEqual(backfill.read_used(path, "2026-12-04"), 0)


class DayCountFailClosedTest(unittest.TestCase):
    def run_pick(self, **over):
        tickets = [held(7), held(8)]
        ctx = base(**over)
        return backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **ctx
        )

    def test_day_known_truth_table(self):
        for bad in ("x", -1, True, None, 1.5):
            with self.subTest(used_today=bad):
                self.assertFalse(backfill._day_known(bad))
        for good in (0, 1, 20):
            with self.subTest(used_today=good):
                self.assertTrue(backfill._day_known(good))

    def test_unreadable_day_count_releases_nothing(self):
        for bad in ("x", -1, True, None, 1.5):
            with self.subTest(used_today=bad):
                found = self.run_pick(used_today=bad)
                self.assertEqual(found.picked, ())
                self.assertEqual(len(found.skipped), 2)
                for _, reason in found.skipped:
                    self.assertIn("day count unreadable", reason)
                self.assertEqual(backfill.skip_category(found.skipped[0][1]), "day-unknown")

    def test_unreadable_day_count_blocks_even_with_daily_cap_off(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(max_per_day=0),
            **base(used_today="x"),
        )
        self.assertEqual(found.picked, ())
        self.assertIn("day count unreadable", found.skipped[0][1])

    def test_unreadable_day_count_summary_names_unknown_daily(self):
        found = self.run_pick(used_today="x")
        line = backfill.summary_line(found, free_slots={"acme": 8}, config=config(), used_today="x")
        self.assertIn("day-unknown", line)
        self.assertIn("daily=-/20", line)
        event = backfill.summary_event(
            found,
            free_slots={"acme": 8},
            config=config(),
            used_today="x",
            released=0,
            at=1796236800.0,
        )
        self.assertEqual(event["used"], -1)

    def test_unreadable_day_count_why_line_names_unknown(self):
        line = backfill.why_line(held(7), config=config(), **base(used_today="x"))
        self.assertIn("day count unreadable", line)


class BodyHashTest(unittest.TestCase):
    def test_body_hash_is_stable_hex(self):
        self.assertEqual(backfill.body_hash("same"), hashlib.sha256(b"same").hexdigest())


def bitem(number, **over):
    """One open board item with hold-friendly defaults."""
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "kind": "issue",
        "title": f"Finding {number}",
        "body": f"body {number}",
        "state": "open",
        "author": "op",
        "labels": ["hold", "priority:low"],
        "priority": "low",
        "assignees": [],
        "url": f"https://example.com/acme/app/{number}",
        "tracker_updated_at": float(1000 + number),
        "fetched_at": float(1000 + number),
        "extra": {},
    }
    params.update(over)
    return board.Item(**params)


def bskip(number=7, code="hold", verdict="skip", project="acme"):
    return drive.Gated(
        project=project,
        repo="acme/app",
        number=number,
        kind="start",
        verdict=verdict,
        reason="x",
        code=code,
    )


def blimits(total=10, ceiling=4):
    return admission.Limits(total=total, projects={"acme": {"floor": 0, "ceiling": ceiling}})


def btracker(number, **over):
    params: dict[str, Any] = {
        "repo": "acme/app",
        "number": number,
        "labels": ["hold", "priority:low"],
        "priority": "low",
        "title": f"Finding {number}",
        "body": f"body {number}",
    }
    params.update(over)
    return reading(**params)


def each_reason_ticket():
    """One held ticket per skip bucket the summary must count. Pure data."""
    return [
        (held(11, priority="normal"), "label-class"),
        (held(12, labels=("hold", "priority:low", "design")), "blocked-label"),
        (held(13, labels=("priority:low",)), "not-held"),
        (held(14, areas=(("ci",),)), "area-overlap"),
        (held(15, title="Shared", body_hash=backfill.body_hash("shared")), "duplicate"),
        (
            held(23, project="tight", repo="acme/tight", title="Tight 23"),
            "no-room",
        ),
        (
            held(24, project="wide", repo="acme/wide", areas=(("ci",),)),
            "area-overlap",
        ),
    ]


class SkipCategoryTest(unittest.TestCase):
    def test_each_pick_reason_classifies_to_a_named_bucket(self):
        tickets = [held(21)]
        tickets.extend(ticket for ticket, _ in each_reason_ticket())
        tickets.append(held(22, title="Shared", body_hash=backfill.body_hash("shared")))
        ctx = base(
            claimed_areas={
                "acme": {("ci",)},
                "tight": set(),
                "wide": [("ci",), ("ci",)],
            },
            free_slots={"acme": 8, "tight": 1, "wide": 8},
            proceeding={"tight": 1},
            branch_ok={"acme/app": True, "acme/tight": True, "acme/wide": True},
            area_limits={"wide": (2, {}, "area:")},
        )
        found = backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **ctx
        )
        for _, reason in found.skipped:
            self.assertNotEqual(backfill.skip_category(reason), "other", reason)
        total = len(found.picked) + len(found.skipped)
        counts = backfill.skip_counts(found)
        self.assertEqual(sum(counts.values()), len(found.skipped))
        self.assertEqual(total, len(tickets))
        for ticket, want in each_reason_ticket():
            with self.subTest(ticket=(ticket.project, ticket.number)):
                reasons = [reason for row, reason in found.skipped if row.number == ticket.number]
                self.assertEqual(len(reasons), 1)
                self.assertEqual(backfill.skip_category(reasons[0]), want)

    def test_buckets_pin_their_text(self):
        cases = {
            "backfill disabled, held for the maintainer": "disabled",
            "project acme has no room for a release: 5 free slots "
            "with 5 proceeding rows, backfill needs 1": "no-room",
            "project acme has 0 free slots, backfill needs 1": "no-free-slot",
            "daily bound exhausted (used 20 of 20)": "daily-bound",
            "day count unreadable, backfill waits": "day-unknown",
            "duplicate of another open ticket, reported once as a group": "duplicate",
            "not held by 'hold'": "not-held",
            "class 'normal' not in backfill classes (low)": "label-class",
            "carries blocked label 'design', backfill never releases it": "blocked-label",
            "area ci overlaps a claimed or running ticket's areas": "area-overlap",
            "area ci at limit 2 with 2 overlapping claimed or running areas, "
            "backfill releases nothing": "area-overlap",
            "area ci at limit 1 with 1 overlapping claimed or released areas, "
            "backfill releases nothing": "area-per-pass",
            "area ci at limit 2 with 2 overlapping claimed or released areas, "
            "backfill releases nothing": "area-per-pass",
            "default branch is red, backfill waits for green": "branch-not-green",
            "default branch is unreadable, backfill waits for green": "branch-not-green",
            "per-pass bound is zero, backfill releases nothing": "per-pass-bound",
            "per-pass bound reached (3)": "per-pass-bound",
        }
        for reason, want in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(backfill.skip_category(reason), want)

    def test_unknown_text_reads_other(self):
        self.assertEqual(backfill.skip_category("something new"), "other")
        self.assertEqual(backfill.skip_category(""), "other")

    def test_top_category_breaks_ties_alphabetically(self):
        self.assertEqual(backfill.top_category({"b-cat": 1, "a-cat": 1}), "a-cat")
        self.assertEqual(
            backfill.top_category({"b-cat": 2, "a-cat": 1}),
            "b-cat",
        )
        self.assertIsNone(backfill.top_category({}))


class SummaryLineTest(unittest.TestCase):
    def run_pick(self, **over):
        tickets = [held(7), held(8)]
        ctx = base(**over)
        return backfill.pick(
            tickets, [backfill.open_of(t) for t in tickets], config=config(), **ctx
        )

    def test_release_line_names_counts_slots_and_daily(self):
        found = self.run_pick()
        line = backfill.summary_line(found, free_slots={"acme": 8}, config=config(), used_today=3)
        self.assertTrue(line.startswith("backfill: summary: "), line)
        self.assertIn("held=2", line)
        self.assertIn("released=2", line)
        self.assertIn("skipped=-", line)
        self.assertIn("free=acme:8", line)
        self.assertIn("daily=3/20", line)

    def test_zero_release_line_counts_every_skip_bucket(self):
        found = self.run_pick(free_slots={"acme": 0})
        line = backfill.summary_line(found, free_slots={"acme": 0}, config=config(), used_today=0)
        self.assertIn("held=2", line)
        self.assertIn("released=0", line)
        self.assertIn("no-free-slot:2", line)
        self.assertIn("free=acme:0", line)

    def test_summary_names_free_slots_per_project(self):
        found = self.run_pick()
        line = backfill.summary_line(
            found, free_slots={"other": 2, "acme": 8}, config=config(), used_today=0
        )
        self.assertIn("free=acme:8,other:2", line)

    def test_summary_names_proceeding_rows_and_release_room(self):
        found = self.run_pick(proceeding={"acme": 2})
        line = backfill.summary_line(
            found,
            free_slots={"acme": 5},
            proceeding={"acme": 2},
            config=config(),
            used_today=0,
        )
        self.assertIn("free=acme:5", line)
        self.assertIn("proceeding=acme:2", line)
        self.assertIn("release_room=acme:3", line)

    def test_summary_names_release_room_per_project(self):
        found = self.run_pick(
            free_slots={"acme": 5, "other": 1}, proceeding={"acme": 2, "other": 1}
        )
        line = backfill.summary_line(
            found,
            free_slots={"acme": 5, "other": 1},
            proceeding={"acme": 2, "other": 1},
            config=config(),
            used_today=0,
        )
        self.assertIn("release_room=acme:3,other:0", line)

    def test_summary_without_projects_reads_dashes(self):
        found = self.run_pick(free_slots={})
        line = backfill.summary_line(
            found, free_slots={}, proceeding={}, config=config(), used_today=0
        )
        self.assertIn("free=-", line)
        self.assertIn("proceeding=-", line)
        self.assertIn("release_room=-", line)

    def test_summary_names_daily_bound_with_used_and_cap(self):
        found = self.run_pick(used_today=20)
        line = backfill.summary_line(found, free_slots={"acme": 8}, config=config(), used_today=20)
        self.assertIn("daily=20/20", line)
        self.assertIn("daily-bound:2", line)

    def test_summary_without_a_daily_cap_reads_off(self):
        found = self.run_pick()
        cfg = config(max_per_day=0)
        line = backfill.summary_line(found, free_slots={"acme": 8}, config=cfg, used_today=5)
        self.assertIn("daily=5/off", line)

    def test_disabled_config_summarizes_disabled_skips(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(enabled=False),
            **base(),
        )
        line = backfill.summary_line(
            found, free_slots={"acme": 8}, config=config(enabled=False), used_today=0
        )
        self.assertIn("released=0", line)
        self.assertIn("disabled:1", line)

    def test_preview_line_says_would_release(self):
        found = self.run_pick()
        line = backfill.summary_line(
            found, free_slots={"acme": 8}, config=config(), used_today=0, preview=True
        )
        self.assertTrue(line.startswith("backfill: preview: "), line)
        self.assertIn("would-release=2", line)
        self.assertNotIn(" released=", line)


class SummaryEventTest(unittest.TestCase):
    def test_event_carries_release_counts_and_top_reason(self):
        tickets = [held(7), held(8)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 0}),
        )
        event = backfill.summary_event(
            found,
            free_slots={"acme": 0},
            config=config(),
            used_today=0,
            released=0,
            at=1796236800.0,
        )
        self.assertEqual(event["event"], "backfill-summary")
        self.assertEqual(event["at"], 1796236800.0)
        self.assertEqual(event["released"], 0)
        self.assertEqual(event["held"], 2)
        self.assertEqual(event["skipped"], {"no-free-slot": 2})
        self.assertEqual(event["free"], {"acme": 0})
        self.assertEqual(event["used"], 0)
        self.assertEqual(event["cap"], 20)
        self.assertEqual(event["top"], "no-free-slot")
        import json

        json.dumps(event)

    def test_event_carries_proceeding_rows_and_release_room(self):
        tickets = [held(7), held(8)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(free_slots={"acme": 5}, proceeding={"acme": 2}),
        )
        event = backfill.summary_event(
            found,
            free_slots={"acme": 5},
            proceeding={"acme": 2},
            config=config(),
            used_today=1,
            released=1,
            at=1796236800.0,
        )
        self.assertEqual(event["proceeding"], {"acme": 2})
        self.assertEqual(event["release_room"], {"acme": 3})
        self.assertEqual(event["free"], {"acme": 5})
        import json

        json.dumps(event)

    def test_event_without_skips_has_no_top_reason(self):
        tickets = [held(7)]
        found = backfill.pick(
            tickets,
            [backfill.open_of(t) for t in tickets],
            config=config(),
            **base(),
        )
        event = backfill.summary_event(
            found,
            free_slots={"acme": 8},
            config=config(),
            used_today=1,
            released=1,
            at=1796236800.0,
        )
        self.assertEqual(event["released"], 1)
        self.assertEqual(event["skipped"], {})
        self.assertIsNone(event["top"])


class RunBackfillTest(unittest.TestCase):
    def run_step(self, tmp, **over):
        out, err, events = io.StringIO(), io.StringIO(), []
        params: dict[str, Any] = {
            "config": config(),
            "items": [bitem(7)],
            "gated": [bskip()],
            "live_set": set(),
            "limits": blimits(),
            "driven": {"acme": ["acme/app"]},
            "hold_label": "hold",
            "hold_labels": {},
            "branch_green": {"acme/app": True},
            "area_configs": {},
            "tracker_factory": lambda repo: FakeTracker(items=[btracker(7)]),
            "backfill_path": os.path.join(tmp, "backfill-day.json"),
            "today": "2026-12-03",
            "now": 1796236800.0,
            "out": out,
            "err": err,
            "note": events.append,
        }
        params.update(over)
        released = drive.run_backfill(**params)
        return released, out.getvalue(), err.getvalue(), events

    def test_idle_pass_releases_the_held_ticket(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, err, events = self.run_step(tmp)
        self.assertEqual(released, 1)
        self.assertIn(
            "backfill: released acme/app#7 with 4 release room "
            "(4 free slots minus 0 proceeding rows)",
            out,
        )
        self.assertEqual(err, "")
        kinds = [entry["event"] for entry in events]
        self.assertIn("backfill-release", kinds)

    def test_release_writes_comment_and_count(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            tracker = FakeTracker(items=[btracker(7)])
            released, _, _, _ = self.run_step(tmp, tracker_factory=lambda repo: tracker)
            self.assertEqual(released, 1)
            self.assertEqual(
                tracker.posted_comments[("acme/app", 7)],
                ["released by backfill with 4 release room (4 free slots minus 0 proceeding rows)"],
            )
            self.assertEqual(
                backfill.read_used(os.path.join(tmp, "backfill-day.json"), "2026-12-03"), 1
            )

    def test_later_releases_name_the_room_net_of_earlier_releases(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [bitem(n) for n in (7, 8, 9)]
            tracker = FakeTracker(
                items=[btracker(n, title=f"Finding {n}", body=f"body {n}") for n in (7, 8, 9)]
            )
            released, out, _, events = self.run_step(
                tmp,
                items=items,
                gated=[bskip(verdict="start", code=""), bskip(8, verdict="start", code="")],
                limits=blimits(total=10, ceiling=5),
                tracker_factory=lambda repo: tracker,
            )
        self.assertEqual(released, 3)
        self.assertIn("backfill: released acme/app#7 with 3 release room", out)
        self.assertIn("backfill: released acme/app#8 with 2 release room", out)
        self.assertIn("backfill: released acme/app#9 with 1 release room", out)
        self.assertIn("minus 2 proceeding rows minus 1 earlier release)", out)
        self.assertIn("minus 2 proceeding rows minus 2 earlier releases)", out)
        self.assertEqual(
            tracker.posted_comments[("acme/app", 7)],
            ["released by backfill with 3 release room (5 free slots minus 2 proceeding rows)"],
        )
        self.assertEqual(
            tracker.posted_comments[("acme/app", 8)],
            [
                "released by backfill with 2 release room "
                "(5 free slots minus 2 proceeding rows minus 1 earlier release)"
            ],
        )
        self.assertEqual(
            tracker.posted_comments[("acme/app", 9)],
            [
                "released by backfill with 1 release room "
                "(5 free slots minus 2 proceeding rows minus 2 earlier releases)"
            ],
        )
        rooms = [entry["room"] for entry in events if entry.get("event") == "backfill-release"]
        self.assertEqual(rooms, [3, 2, 1])

    def test_projects_count_earlier_releases_independently(self):
        other = lambda n: bitem(n, repo="acme/other", title=f"Finding {n}", body=f"body {n}")
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [bitem(7), other(8), bitem(9), other(10)]
            tracker = FakeTracker(
                items=[
                    btracker(7),
                    btracker(8, repo="acme/other", title="Finding 8", body="body 8"),
                    btracker(9),
                    btracker(10, repo="acme/other", title="Finding 10", body="body 10"),
                ]
            )
            limits = admission.Limits(
                total=10,
                projects={"acme": {"floor": 0, "ceiling": 5}, "other": {"floor": 0, "ceiling": 3}},
            )
            released, out, _, events = self.run_step(
                tmp,
                items=items,
                gated=[bskip(verdict="start", code=""), bskip(8, verdict="start", code="")],
                limits=limits,
                driven={"acme": ["acme/app"], "other": ["acme/other"]},
                branch_green={"acme/app": True, "acme/other": True},
                tracker_factory=lambda repo: tracker,
                config=config(max_per_pass=10),
            )
        self.assertEqual(released, 4)
        self.assertIn("backfill: released acme/app#7 with 3 release room", out)
        self.assertIn("backfill: released acme/other#8 with 3 release room", out)
        self.assertIn("backfill: released acme/app#9 with 2 release room", out)
        self.assertIn("backfill: released acme/other#10 with 2 release room", out)
        self.assertEqual(
            tracker.posted_comments[("acme/other", 8)],
            ["released by backfill with 3 release room (3 free slots minus 0 proceeding rows)"],
        )
        self.assertEqual(
            tracker.posted_comments[("acme/other", 10)],
            [
                "released by backfill with 2 release room "
                "(3 free slots minus 0 proceeding rows minus 1 earlier release)"
            ],
        )
        rooms = [entry["room"] for entry in events if entry.get("event") == "backfill-release"]
        self.assertEqual(rooms, [3, 3, 2, 2])

    def test_disabled_config_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, err, events = self.run_step(tmp, config=config(enabled=False))
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertEqual(err, "")
        self.assertEqual(len([e for e in events if e.get("event") == "backfill-summary"]), 1)

    def test_proceeding_rows_consume_their_slots(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, events = self.run_step(tmp, gated=[bskip(verdict="start", code="")])
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#7", out)
        self.assertIn(
            "with 3 release room (4 free slots minus 1 proceeding rows)",
            out,
        )
        self.assertIn("proceeding=acme:1", out)
        self.assertIn("release_room=acme:3", out)
        self.assertEqual(len([e for e in events if e.get("event") == "backfill-summary"]), 1)

    def test_proceeding_rows_equal_to_the_free_slots_release_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 4)}
            released, out, _, _ = self.run_step(
                tmp, live_set=live, gated=[bskip(verdict="start", code="")]
            )
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("no-room:1", out)
        self.assertIn("release_room=acme:0", out)

    def test_project_at_its_ceiling_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 5)}
            released, out, _, _ = self.run_step(tmp, live_set=live)
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("no-free-slot:1", out)

    def test_host_cap_binds_before_the_project_ceiling(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            limits = admission.Limits(total=2, projects={"acme": {"floor": 0, "ceiling": 4}})
            items = [bitem(n) for n in (7, 8, 9)]
            tracker = FakeTracker(
                items=[btracker(n, title=f"Finding {n}", body=f"body {n}") for n in (7, 8, 9)]
            )
            released, out, _, _ = self.run_step(
                tmp,
                items=items,
                limits=limits,
                tracker_factory=lambda repo: tracker,
                config=config(max_per_pass=10),
            )
        self.assertEqual(released, 2)
        self.assertIn("backfill: summary: held=3 released=2", out)
        self.assertIn("no-room:1", out)

    def test_two_projects_count_proceeding_rows_separately(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            limits = admission.Limits(
                total=10,
                projects={
                    "acme": {"floor": 0, "ceiling": 5},
                    "other": {"floor": 0, "ceiling": 1},
                },
            )
            other_item = bitem(8, repo="acme/other", title="Finding 8", body="body 8")
            live = {("other", "acme/other", 1)}
            tracker = FakeTracker(
                items=[
                    btracker(7),
                    btracker(8, repo="acme/other", title="Finding 8", body="body 8"),
                ]
            )
            released, out, _, _ = self.run_step(
                tmp,
                items=[bitem(7), other_item],
                gated=[bskip(verdict="start", code=""), bskip(8, project="other")],
                live_set=live,
                limits=limits,
                driven={"acme": ["acme/app"], "other": ["acme/other"]},
                branch_green={"acme/app": True, "acme/other": True},
                tracker_factory=lambda repo: tracker,
            )
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#7", out)
        self.assertIn("release_room=acme:4,other:0", out)
        self.assertIn("proceeding=acme:1,other:0", out)

    def test_full_host_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 11)}
            released, out, _, _ = self.run_step(tmp, live_set=live)
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("no-free-slot:1", out)

    def test_daily_bound_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            for _ in range(20):
                backfill.record_release(path, "2026-12-03")
            released, out, _, _ = self.run_step(tmp)
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("daily-bound:1", out)

    def test_red_branch_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, _ = self.run_step(tmp, branch_green={"acme/app": False})
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("branch-not-green:1", out)

    def test_area_overlap_with_a_claim_releases_nothing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [
                bitem(7, labels=["hold", "priority:low", "area:ci"]),
                bitem(8, labels=["area:ci"], priority="low"),
            ]
            items[1] = bitem(8, labels=["area:ci"], priority="low", agent="drive-abc-8")
            released, out, _, _ = self.run_step(
                tmp,
                items=items,
                tracker_factory=lambda repo: FakeTracker(items=[btracker(7)]),
                area_configs={"acme": ("area:", True, False, 1, {})},
            )
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("area-overlap:1", out)

    def test_duplicates_report_once_and_stay_held(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            items = [
                bitem(7, title="Same", body="same"),
                bitem(8, title="Same", body="same"),
            ]
            released, out, _, events = self.run_step(
                tmp,
                items=items,
                tracker_factory=lambda repo: FakeTracker(
                    items=[btracker(7, title="Same", body="same")]
                ),
            )
        self.assertEqual(released, 0)
        self.assertIn("duplicate group 'Same'", out)
        self.assertIn("backfill-duplicates", [entry["event"] for entry in events])

    def test_tracker_errors_warn_and_continue(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            both = FakeTracker(items=[btracker(7), btracker(9, title="Finding 9", body="body 9")])
            both.comment_errors[("acme/app", 7)] = iface.TrackerError("boom")
            released, out, err, _ = self.run_step(
                tmp,
                items=[bitem(7), bitem(9, title="Finding 9", body="body 9")],
                tracker_factory=lambda repo: both,
            )
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#9", out)
        self.assertIn("cannot release acme/app#7", err)

    def test_rerun_after_release_finds_nothing_held(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            tracker = FakeTracker(items=[btracker(7)])
            released, _, _, _ = self.run_step(tmp, tracker_factory=lambda repo: tracker)
            self.assertEqual(released, 1)
            again, out, _, events = self.run_step(
                tmp,
                items=[bitem(7, labels=["priority:low"])],
                tracker_factory=lambda repo: tracker,
            )
        self.assertEqual(again, 0)
        self.assertIn("backfill: summary: held=0 released=0", out)
        summaries = [e for e in events if e.get("event") == "backfill-summary"]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["held"], 0)

    def test_disabled_config_still_logs_a_summary(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, events = self.run_step(tmp, config=config(enabled=False))
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("disabled:1", out)
        summaries = [e for e in events if e.get("event") == "backfill-summary"]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["released"], 0)
        self.assertEqual(summaries[0]["top"], "disabled")

    def test_no_room_standdown_still_logs_a_summary(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 4)}
            released, out, _, events = self.run_step(
                tmp, live_set=live, gated=[bskip(verdict="start", code="")]
            )
        self.assertEqual(released, 0)
        self.assertIn("backfill: summary: held=1 released=0", out)
        self.assertIn("no-room:1", out)
        summaries = [e for e in events if e.get("event") == "backfill-summary"]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["top"], "no-room")
        self.assertEqual(summaries[0]["proceeding"], {"acme": 1})
        self.assertEqual(summaries[0]["release_room"], {"acme": 0})

    def test_no_free_slots_logs_counts_and_free_slots(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            live = {("acme", "acme/app", n) for n in range(1, 11)}
            released, out, _, events = self.run_step(tmp, live_set=live)
        self.assertEqual(released, 0)
        self.assertIn("released=0", out)
        self.assertIn("no-free-slot:1", out)
        self.assertIn("free=acme:0", out)
        summaries = [e for e in events if e.get("event") == "backfill-summary"]
        self.assertEqual(summaries[0]["free"], {"acme": 0})

    def test_successful_pass_journals_summary_with_release_count(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-step-") as tmp:
            released, out, _, events = self.run_step(tmp)
        self.assertEqual(released, 1)
        self.assertIn("backfill: summary: held=1 released=1", out)
        summaries = [e for e in events if e.get("event") == "backfill-summary"]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["released"], 1)
        self.assertEqual(summaries[0]["held"], 1)
        self.assertEqual(summaries[0]["used"], 0)
        self.assertEqual(summaries[0]["cap"], 20)


def stored_backfill(path, items):
    """A board store file holding the given open items."""
    store = board.open_store(os.path.join(path, "board.sqlite"))
    for item in items:
        store.upsert_item(item, operators=["operator"], now=item.tracker_updated_at)
    return store


def decide(**over):
    """One decide_backfill call with idle defaults."""
    params: dict[str, Any] = {
        "items": [bitem(7)],
        "gated": [bskip()],
        "live_set": set(),
        "limits": blimits(),
        "driven": {"acme": ["acme/app"]},
        "hold_label": "hold",
        "hold_labels": {},
        "area_configs": {},
        "branch_green": {"acme/app": True},
        "config": config(),
        "used_today": 0,
    }
    params.update(over)
    return drive.decide_backfill(**params)


class DecideBackfillTest(unittest.TestCase):
    def test_proceeding_rows_consume_the_room(self):
        found, free, proceeding = decide(gated=[bskip(verdict="start", code="")])
        self.assertEqual(proceeding, {"acme": 1})
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(free, {"acme": 4})

    def test_idle_decision_picks_the_held_ticket(self):
        found, free, proceeding = decide()
        self.assertEqual(proceeding, {})
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(free, {"acme": 4})

    def test_rows_without_a_project_count_nowhere(self):
        found, free, proceeding = decide(gated=[bskip(project="", verdict="start", code="")])
        self.assertEqual(proceeding, {})
        self.assertEqual([t.number for t in found.picked], [7])
        self.assertEqual(free, {"acme": 4})

    def test_host_cap_binds_before_the_project_ceiling(self):
        found, free, proceeding = decide(
            limits=admission.Limits(total=2, projects={"acme": {"floor": 0, "ceiling": 4}})
        )
        self.assertEqual(free, {"acme": 2})
        self.assertEqual(proceeding, {})
        self.assertEqual([t.number for t in found.picked], [7])

    def test_a_limit_of_two_releases_a_held_ticket_with_one_holder(self):
        found, _, _ = decide(
            items=[
                bitem(7, labels=["hold", "priority:low", "area:ci"]),
                bitem(8, labels=["area:ci"], priority="low", agent="drive-abc-8"),
            ],
            area_configs={"acme": ("area:", True, False, 2, {})},
        )
        self.assertEqual([t.number for t in found.picked], [7])

    def test_a_limit_of_two_holds_a_held_ticket_with_two_holders(self):
        found, _, _ = decide(
            items=[
                bitem(7, labels=["hold", "priority:low", "area:ci"]),
                bitem(8, labels=["area:ci"], priority="low", agent="drive-abc-8"),
                bitem(9, labels=["area:ci"], priority="low", agent="drive-def-9"),
            ],
            area_configs={"acme": ("area:", True, False, 2, {})},
        )
        self.assertEqual(found.picked, ())
        reasons = [reason for _, reason in found.skipped]
        self.assertEqual(len(reasons), 1)
        self.assertIn("at limit 2", reasons[0])

    def test_an_area_misconfigured_project_stays_held_while_others_release(self):
        found, _, _ = decide(
            items=[
                bitem(7, repo="acme/blue-app"),
                bitem(8, repo="acme/green-app", title="Finding 8", body="body 8"),
            ],
            driven={"blue": ["acme/blue-app"], "green": ["acme/green-app"]},
            limits=admission.Limits(
                total=10,
                projects={"blue": {"floor": 0, "ceiling": 4}, "green": {"floor": 0, "ceiling": 4}},
            ),
            branch_green={"acme/blue-app": True, "acme/green-app": True},
            area_configs={"green": ("area:", True, False, 1, {})},
            area_errors={"blue": "korapy drive: misconfigured drive.area_caps"},
        )
        self.assertEqual([(t.project, t.number) for t in found.picked], [("green", 8)])
        reasons = [reason for _, reason in found.skipped]
        self.assertEqual(len(reasons), 1)
        self.assertIn("area limits misconfigured", reasons[0])

    def test_two_projects_split_free_slots_and_proceeding_rows(self):
        other_item = bitem(8, repo="acme/other", title="Finding 8", body="body 8")
        found, free, proceeding = decide(
            items=[bitem(7), other_item],
            gated=[bskip(verdict="start", code=""), bskip(verdict="review", code="")],
            live_set={("other", "acme/other", 1)},
            limits=admission.Limits(
                total=10,
                projects={
                    "acme": {"floor": 0, "ceiling": 5},
                    "other": {"floor": 0, "ceiling": 1},
                },
            ),
            driven={"acme": ["acme/app"], "other": ["acme/other"]},
            branch_green={"acme/app": True, "acme/other": True},
        )
        self.assertEqual(free, {"acme": 5, "other": 0})
        self.assertEqual(proceeding, {"acme": 2})
        self.assertEqual([(t.project, t.number) for t in found.picked], [("acme", 7)])


class BareLowClassTest(unittest.TestCase):
    """The backfill reads a bare `low` label as the low class: the one
    priority-class resolver maps labels to classes, Fakes only."""

    def test_bare_low_candidate_resolves_to_low(self):
        found, _, _ = decide(items=[bitem(7, labels=["hold", "bug", "low"], priority="")])
        self.assertEqual([(t.number, t.priority) for t in found.picked], [(7, "low")])

    def test_bare_low_ticket_releases_like_a_prefixed_low(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-bare-") as tmp:
            tracker = FakeTracker(items=[btracker(7, labels=["hold", "low"], priority="")])
            out, err = io.StringIO(), io.StringIO()
            released = drive.run_backfill(
                config=config(),
                items=[bitem(7, labels=["hold", "bug", "low"], priority="")],
                gated=[bskip()],
                live_set=set(),
                limits=blimits(),
                driven={"acme": ["acme/app"]},
                hold_label="hold",
                hold_labels={},
                branch_green={"acme/app": True},
                area_configs={},
                tracker_factory=lambda repo: tracker,
                backfill_path=os.path.join(tmp, "backfill-day.json"),
                today="2026-12-03",
                now=1796236800.0,
                out=out,
                err=err,
                note=lambda event: None,
            )
        self.assertEqual(released, 1)
        self.assertIn("backfill: released acme/app#7", out.getvalue())

    def test_prefixed_label_beats_bare_low_in_the_filter(self):
        found, _, _ = decide(
            items=[bitem(7, labels=["hold", "priority:normal", "low"], priority="normal")]
        )
        self.assertEqual(found.picked, ())
        reasons = [reason for _, reason in found.skipped]
        self.assertEqual(len(reasons), 1)
        self.assertIn("class 'normal' not in backfill classes (low)", reasons[0])

    def test_ticket_without_a_class_label_stays_held(self):
        found, _, _ = decide(items=[bitem(7, labels=["hold", "bug"], priority="")])
        self.assertEqual(found.picked, ())
        reasons = [reason for _, reason in found.skipped]
        self.assertEqual(len(reasons), 1)
        self.assertIn("class '' not in backfill classes (low)", reasons[0])

    def test_urgent_ticket_never_backfills(self):
        found, _, _ = decide(
            items=[bitem(7, labels=["hold", "priority:urgent"], priority="urgent")]
        )
        self.assertEqual(found.picked, ())
        reasons = [reason for _, reason in found.skipped]
        self.assertEqual(len(reasons), 1)
        self.assertIn("class 'urgent' not in backfill classes (low)", reasons[0])


class TicketContextTest(unittest.TestCase):
    def context(
        self,
        tmp,
        *,
        live=frozenset(),
        used=0,
        forge="green",
        area_configs=None,
        day="2026-12-03",
        rows=None,
    ):
        from unittest import mock

        from tests.test_drive_branch_green import FakeBranchForge

        if rows is None:
            rows = [
                bitem(7, labels=["hold", "priority:low", "area:ci"]),
                bitem(8, labels=["area:ci"], agent="drive-abc-8"),
            ]
        path = os.path.join(tmp, "backfill-day.json")
        for _ in range(used):
            backfill.record_release(path, day)
        if forge == "green":
            forge = FakeBranchForge(green={"acme/app"})
        with (
            mock.patch.object(drive, "_default_live", lambda _r, **_k: set(live)),
            mock.patch.object(
                drive,
                "_default_host_inputs",
                lambda _r: (blimits(), "hold"),
            ),
            mock.patch.object(
                drive,
                "area_configs_for",
                lambda _r: (area_configs, {}) if area_configs is not None else ({}, {}),
            ),
        ):
            return drive.backfill_ticket_context(
                registered=[],
                repo_map={"acme": {"app": "acme/app"}},
                driven={"acme": ["acme/app"]},
                repo="acme/app",
                rows=rows,
                forge=forge,
                day_path=path,
                today=day,
            )

    def test_context_resolves_free_slots_branch_used_and_areas(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-ctx-") as tmp:
            project, free, used, branch_ok, claimed, prefix, limits = self.context(
                tmp,
                live={("acme", "acme/app", 9)},
                used=2,
                area_configs={"acme": ("area:", True, False, 1, {})},
            )
        self.assertEqual(project, "acme")
        self.assertEqual(free, {"acme": 3})
        self.assertEqual(used, 2)
        self.assertEqual(branch_ok, {"acme/app": True})
        self.assertEqual(claimed, {"acme": [("ci",)]})
        self.assertEqual(prefix, "area:")
        self.assertEqual(limits, (1, {}))

    def test_context_without_a_forge_reads_no_branch(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-ctx-") as tmp:
            _, _, _, branch_ok, _, _, _ = self.context(tmp, forge=None)
        self.assertEqual(branch_ok, {})

    def test_context_raises_on_an_unresolvable_project(self):
        from unittest import mock

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-ctx-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            with mock.patch.object(
                drive,
                "area_configs_for",
                lambda _registered: ({}, {"acme": "drive.area_caps key 'other:ci' names no area"}),
            ):
                with self.assertRaises(ValueError):
                    drive.backfill_ticket_context(
                        registered=[],
                        repo_map={"acme": {"app": "acme/app"}},
                        driven={"acme": ["acme/app"]},
                        repo="acme/app",
                        rows=[bitem(7)],
                        forge=None,
                        day_path=path,
                        today="2026-12-03",
                    )

    def test_context_raises_without_a_driving_project(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-ctx-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            with self.assertRaises(ValueError):
                drive.backfill_ticket_context(
                    registered=[],
                    repo_map={},
                    driven={},
                    repo="acme/app",
                    rows=[bitem(7)],
                    forge=None,
                    day_path=path,
                    today="2026-12-03",
                )


class PlanPreviewTest(unittest.TestCase):
    def run_plan(self, tmp, **over):
        from korapy import projects as projects_mod

        store = stored_backfill(tmp, [bitem(7)])
        out, err = io.StringIO(), io.StringIO()
        params: dict[str, Any] = {
            "plan": True,
            "store": store,
            "lock_path": os.path.join(tmp, "drive.lock"),
            "out": out,
            "err": err,
            "now": 1796236800.0,
            "projects_fn": lambda: [
                projects_mod.Project(
                    name="acme",
                    unit_prefix="acme-agent-",
                    root=os.path.join(tmp, "ops"),
                    eligibility=None,
                )
            ],
            "live": frozenset(),
            "limits": blimits(),
            "quotas": {},
            "ledger": {},
            "pool": {},
            "read_labels": lambda kind, repo, number: [],
            "hold_label": "hold",
            "driven": {"acme": ["acme/app"]},
            "branch_green": {"acme/app": True},
            "backfill_config": config(),
            "backfill_day_path": os.path.join(tmp, "backfill-day.json"),
            "backfill_today": "2026-12-03",
        }
        params.update(over)
        code = drive.run_pass(**params)
        rows = list(store.items(state="open"))
        store.close()
        return code, out.getvalue(), err.getvalue(), rows

    def test_plan_prints_preview_without_releasing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            code, out, err, rows = self.run_plan(tmp)
        self.assertEqual(code, 0)
        self.assertIn(
            "backfill: preview: would release acme/app#7 class low with 4 release room "
            "(4 free slots minus 0 proceeding rows)",
            out,
        )
        self.assertIn("backfill: preview: held=1 would-release=1", out)
        self.assertIn("free=acme:4", out)
        self.assertIn("daily=0/20", out)
        self.assertEqual([sorted(item.labels) for item in rows], [["hold", "priority:low"]])
        self.assertFalse(os.path.exists(os.path.join(tmp, "backfill-day.json")))
        self.assertNotIn("backfill", err)

    def test_plan_preview_counts_proceeding_rows_like_the_pass(self):
        from korapy import projects as projects_mod

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            store = stored_backfill(tmp, [bitem(7)])
            out, err = io.StringIO(), io.StringIO()
            gated = [bskip(verdict="start", code="")]
            result = drive.plan_backfill_preview(
                store=store,
                out=out,
                err=err,
                now=1796236800.0,
                gated=gated,
                projects_fn=lambda: [
                    projects_mod.Project(
                        name="acme",
                        unit_prefix="acme-agent-",
                        root=os.path.join(tmp, "ops"),
                        eligibility=None,
                    )
                ],
                live=frozenset(),
                limits=blimits(),
                quotas={},
                ledger={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                pool={},
                repo_map=None,
                driven={"acme": ["acme/app"]},
                branch_green={"acme/app": True},
                config=config(),
                day_path=os.path.join(tmp, "backfill-day.json"),
                today="2026-12-03",
            )
            store.close()
        self.assertIsNotNone(result)
        lines, doc = result
        text = "\n".join(lines)
        self.assertIn("backfill: preview: would release acme/app#7", text)
        self.assertIn(
            "with 3 release room (4 free slots minus 1 proceeding rows)",
            text,
        )
        self.assertIn("proceeding=acme:1", text)
        self.assertIn("release_room=acme:3", text)
        found, _, _ = decide(gated=gated)
        self.assertEqual(
            [ticket.number for ticket in found.picked],
            [row["number"] for row in doc["would_release"]],
        )

    def test_plan_preview_names_the_net_room_per_release(self):
        from korapy import projects as projects_mod

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            store = stored_backfill(tmp, [bitem(n) for n in (7, 8, 9)])
            out, err = io.StringIO(), io.StringIO()
            gated = [bskip(verdict="start", code=""), bskip(8, verdict="start", code="")]
            result = drive.plan_backfill_preview(
                store=store,
                out=out,
                err=err,
                now=1796236800.0,
                gated=gated,
                projects_fn=lambda: [
                    projects_mod.Project(
                        name="acme",
                        unit_prefix="acme-agent-",
                        root=os.path.join(tmp, "ops"),
                        eligibility=None,
                    )
                ],
                live=frozenset(),
                limits=blimits(total=10, ceiling=5),
                quotas={},
                ledger={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                pool={},
                repo_map=None,
                driven={"acme": ["acme/app"]},
                branch_green={"acme/app": True},
                config=config(),
                day_path=os.path.join(tmp, "backfill-day.json"),
                today="2026-12-03",
            )
            store.close()
        self.assertIsNotNone(result)
        lines, _ = result
        text = "\n".join(lines)
        self.assertIn("would release acme/app#7 class low with 3 release room", text)
        self.assertIn("would release acme/app#8 class low with 2 release room", text)
        self.assertIn("would release acme/app#9 class low with 1 release room", text)
        self.assertIn("minus 1 earlier release)", text)
        self.assertIn("minus 2 earlier releases)", text)

    def test_plan_with_disabled_backfill_shows_disabled_preview(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            code, out, _, _ = self.run_plan(tmp, backfill_config=config(enabled=False))
        self.assertEqual(code, 0)
        self.assertIn("backfill: preview: held=1 would-release=0", out)
        self.assertIn("disabled:1", out)
        self.assertNotIn("would release acme/app#7", out)

    def test_plan_without_backfill_config_prints_no_preview(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            code, out, _, _ = self.run_plan(tmp, backfill_config=None)
        self.assertEqual(code, 0)
        self.assertNotIn("backfill:", out)

    def test_preview_releases_the_healthy_project_past_a_bad_one(self):
        from korapy import projects as projects_mod

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            blue_root = os.path.join(tmp, "ops", "blue")
            green_root = os.path.join(tmp, "ops", "green")
            os.makedirs(blue_root)
            os.makedirs(green_root)
            with open(os.path.join(blue_root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[drive]\narea_prefix = "area:"\n[drive.area_caps]\n"other:ci" = 1\n')
            with open(os.path.join(green_root, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[drive]\narea_prefix = "area:"\n')
            store = stored_backfill(
                tmp,
                [
                    bitem(7, repo="acme/blue-app"),
                    bitem(8, repo="acme/green-app", title="Finding 8", body="body 8"),
                ],
            )
            out, err = io.StringIO(), io.StringIO()
            result = drive.plan_backfill_preview(
                store=store,
                out=out,
                err=err,
                now=1796236800.0,
                gated=[],
                projects_fn=lambda: [
                    projects_mod.Project(
                        name="blue",
                        unit_prefix="blue-agent-",
                        root=blue_root,
                        eligibility=None,
                    ),
                    projects_mod.Project(
                        name="green",
                        unit_prefix="green-agent-",
                        root=green_root,
                        eligibility=None,
                    ),
                ],
                live=frozenset(),
                limits=admission.Limits(
                    total=10,
                    projects={
                        "blue": {"floor": 0, "ceiling": 4},
                        "green": {"floor": 0, "ceiling": 4},
                    },
                ),
                quotas={},
                ledger={},
                read_labels=lambda kind, repo, number: [],
                hold_label="hold",
                pool={},
                repo_map=None,
                driven={"blue": ["acme/blue-app"], "green": ["acme/green-app"]},
                branch_green={"acme/blue-app": True, "acme/green-app": True},
                config=config(),
                day_path=os.path.join(tmp, "backfill-day.json"),
                today="2026-12-03",
            )
            store.close()
        self.assertIsNotNone(result)
        assert result is not None
        lines, doc = result
        text = "\n".join(lines)
        self.assertIn("would release acme/green-app#8", text)
        self.assertNotIn("would release acme/blue-app#7", text)
        self.assertIn("held=2 would-release=1", text)
        self.assertEqual(
            doc["would_release"],
            [{"project": "green", "repo": "acme/green-app", "number": 8}],
        )
        # The gate problems carry the bad project's message once, so the
        # preview itself prints nothing.
        self.assertEqual(err.getvalue(), "")

    def test_plan_json_carries_the_preview_without_releasing(self):
        import json

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-plan-") as tmp:
            code, out, _, rows = self.run_plan(tmp, as_json=True)
        self.assertEqual(code, 0)
        document = json.loads(out.splitlines()[-1])
        self.assertEqual(
            document["backfill"]["would_release"],
            [{"number": 7, "project": "acme", "repo": "acme/app"}],
        )
        self.assertEqual(document["backfill"]["summary"]["released"], 0)
        self.assertEqual(document["backfill"]["summary"]["held"], 1)
        self.assertEqual([sorted(item.labels) for item in rows], [["hold", "priority:low"]])
        self.assertFalse(os.path.exists(os.path.join(tmp, "backfill-day.json")))


if __name__ == "__main__":
    unittest.main()
