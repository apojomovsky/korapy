"""Read-only health report: `korapy doctor`, over fakes at every seam."""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from typing import Any
from unittest import mock

from korapy import cli, deps, doctor, lane, mergesetup, registry, units


def _quiet_git(*argv, **kwargs):
    raise AssertionError("no git spawn for an explicit tracker.repo")


def proc(stdout="", returncode=0):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")


def fake_run(stdout="Linger=yes\n", returncode=0, error=None):
    def run(argv):
        if error is not None:
            raise error
        return proc(stdout, returncode)

    return run


def dep(name, problem=None, version="1.0"):
    entry = deps.Dep(name=name, why="a test program", probe=(name, "--version"))
    return deps.Result(entry, None if problem else version, problem)


def live_entry(ticket=True):
    entry = {"id": "agent-1", "host": "host-1", "pid": 4242}
    if ticket:
        entry["ticket"] = {"project": "", "repo": "demo", "number": 7}
    return entry


def env(**overrides):
    fields: dict[str, Any] = {
        "dep_results": (dep("git"),),
        "account_problems": (),
        "settings_error": None,
        "state_error": None,
        "user": "tester",
        "unit_prefix": "korapy-agent-",
        "run": fake_run(),
        "list_fn": lambda prefix: [],
        "reader_errors": (),
        "registry_rows": ((live_entry(), registry.LIVE),),
    }
    fields.update(overrides)
    return doctor.Env(**fields)


def names(checks):
    return [check.name for check in checks]


class AllOk(unittest.TestCase):
    def test_every_check_passes_and_the_exit_is_zero(self):
        checks = doctor.run_checks(env())
        self.assertTrue(checks)
        self.assertTrue(all(check.status == "ok" for check in checks))
        self.assertEqual(
            names(checks),
            [
                "deps",
                "accounts",
                "settings",
                "state-dir",
                "tui-saved-copy",
                "linger",
                "user-manager",
                "quota-readers",
                "registry",
                "prompts",
            ],
        )
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_warnings_alone_still_exit_zero(self):
        checks = doctor.run_checks(
            env(run=fake_run("Linger=no\n"), registry_rows=((live_entry(False), registry.LIVE),))
        )
        self.assertEqual(
            {check.name: check.status for check in checks},
            {
                "deps": "ok",
                "accounts": "ok",
                "settings": "ok",
                "state-dir": "ok",
                "tui-saved-copy": "ok",
                "linger": "warn",
                "user-manager": "ok",
                "quota-readers": "ok",
                "registry": "warn",
                "prompts": "ok",
            },
        )
        self.assertEqual(doctor.exit_code(checks), 0)


class EachCheckFailingAlone(unittest.TestCase):
    def test_a_missing_program_is_a_failing_deps_row_with_its_fix(self):
        entry = deps.Dep(
            name="git",
            why="clones",
            probe=("git", "--version"),
            apt="git",
        )
        checks = doctor.run_checks(env(dep_results=(deps.Result(entry, None, "missing"),)))
        failed = [check for check in checks if check.name.startswith("deps")]
        self.assertEqual(names(failed), ["deps:git"])
        self.assertEqual(failed[0].status, "fail")
        self.assertIn("missing", failed[0].detail)
        self.assertIn("sudo apt install -y git", failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_an_optional_program_missing_is_not_a_failure(self):
        entry = deps.Dep(
            name="tailscale",
            why="multi-host",
            probe=("tailscale", "version"),
            optional=True,
            install="curl -fsSL https://tailscale.com/install.sh | sh",
        )
        checks = doctor.run_checks(env(dep_results=(deps.Result(entry, None, "missing"),)))
        found = [check for check in checks if check.name == "deps"]
        self.assertEqual([check.status for check in found], ["ok"])

    def test_a_muse_major_bump_is_a_failing_deps_row_with_the_cutover_hint(self):
        entry = next(d for d in deps.load() if d.name == "muse")
        result = deps.check(entry, lambda argv, paths: "muse 2.0.1\n")
        self.assertFalse(result.ok)
        checks = doctor.run_checks(env(dep_results=(result,)))
        failed = [check for check in checks if check.name == "deps:muse"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("below 2", failed[0].detail)
        self.assertIn("Muse Code installation instructions", failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_deps_load_error_is_a_failing_deps_row_with_exit_1(self):
        checks = doctor.run_checks(env(deps_error="system_deps.toml: bad toml"))
        failed = [check for check in checks if check.name == "deps"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("bad toml", failed[0].detail)
        self.assertTrue(failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_account_problems_fail(self):
        checks = doctor.run_checks(env(account_problems=("accounts.toml: boom",)))
        self.assertEqual([check.status for check in checks if check.name == "accounts"], ["fail"])
        self.assertIn("boom", [c.detail for c in checks if c.name == "accounts"][0])
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_settings_error_fails(self):
        checks = doctor.run_checks(env(settings_error="/x/config.toml: bad value"))
        failed = [check for check in checks if check.name == "settings"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("bad value", failed[0].detail)
        self.assertTrue(failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_an_unwritable_state_dir_fails(self):
        checks = doctor.run_checks(env(state_error="/x/state is not writable: denied"))
        failed = [check for check in checks if check.name == "state-dir"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("denied", failed[0].detail)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_linger_off_is_a_warning_with_the_enable_command(self):
        seen = []

        def run(argv):
            seen.append(argv)
            return proc("Linger=no\n")

        checks = doctor.run_checks(env(run=run))
        failed = [check for check in checks if check.name == "linger"]
        self.assertEqual([check.status for check in failed], ["warn"])
        self.assertIn('loginctl enable-linger "$USER"', failed[0].fix)
        self.assertEqual(seen, [["loginctl", "show-user", "tester", "--property=Linger"]])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_an_unreachable_loginctl_fails_with_exit_3(self):
        checks = doctor.run_checks(env(run=fake_run(error=OSError("no bus"))))
        failed = [check for check in checks if check.name == "linger"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_a_failing_loginctl_fails_with_exit_3(self):
        checks = doctor.run_checks(env(run=fake_run("", returncode=1)))
        failed = [check for check in checks if check.name == "linger"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_an_unreachable_manager_fails_with_exit_3(self):
        def list_fn(prefix):
            raise units.Unreachable("cannot list units: refused")

        checks = doctor.run_checks(env(list_fn=list_fn))
        failed = [check for check in checks if check.name == "user-manager"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("refused", failed[0].detail)
        self.assertTrue(failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_listed_units_are_counted(self):
        checks = doctor.run_checks(
            env(list_fn=lambda prefix: [("korapy-agent-demo-7", "active", "running")])
        )
        found = [check for check in checks if check.name == "user-manager"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertIn("1", found[0].detail)

    def test_a_reader_that_fails_to_import_fails(self):
        checks = doctor.run_checks(
            env(reader_errors=(("provider-a", "no.such:Reader", "does not import"),))
        )
        failed = [check for check in checks if "quota-readers" in check.name]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].status, "fail")
        self.assertIn("provider-a", failed[0].name)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_live_agent_without_a_ticket_warns(self):
        checks = doctor.run_checks(env(registry_rows=((live_entry(False), registry.LIVE),)))
        found = [check for check in checks if check.name == "registry"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("no ticket", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_registry_counts_by_state(self):
        checks = doctor.run_checks(
            env(
                registry_rows=(
                    (live_entry(), registry.LIVE),
                    (live_entry(False), registry.LIVE),
                    (live_entry(False), registry.STALE),
                )
            )
        )
        found = [check for check in checks if check.name == "registry"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("live=2", found[0].detail)
        self.assertIn("stale=1", found[0].detail)
        self.assertIn("finished=0", found[0].detail)


NOW = 1_800_000_000.0


def finished_entry(run_s, gap_s=0.0):
    return {
        "id": "agent-1",
        "started_at": NOW - gap_s - run_s,
        "ended_at": NOW - gap_s,
        "outcome": "ok",
    }


def reviewer_entry(run_s, gap_s=0.0):
    return {**finished_entry(run_s, gap_s), "role": "reviewer"}


class MaxTime(unittest.TestCase):
    def test_no_row_without_a_limit_reading(self):
        rows = ((finished_entry(4 * 3600), registry.FINISHED),)
        checks = doctor.run_checks(env(registry_rows=rows))
        self.assertNotIn("agents.max_time", names(checks))

    def test_no_row_without_finished_runs(self):
        checks = doctor.run_checks(
            env(registry_rows=((live_entry(), registry.LIVE),), max_time_s=3600.0)
        )
        self.assertNotIn("agents.max_time", names(checks))

    def test_ok_when_the_limit_covers_the_longest_run(self):
        rows = (
            (finished_entry(3600), registry.FINISHED),
            (finished_entry(2 * 3600), registry.FINISHED),
        )
        checks = doctor.run_checks(env(registry_rows=rows, max_time_s=3 * 3600.0))
        found = [check for check in checks if check.name == "agents.max_time"]
        self.assertEqual([check.status for check in found], ["ok"])

    def test_warn_when_the_limit_is_shorter_than_the_longest_run(self):
        rows = (
            (finished_entry(3600), registry.FINISHED),
            (finished_entry(4 * 3600), registry.FINISHED),
        )
        checks = doctor.run_checks(env(registry_rows=rows, max_time_s=3 * 3600.0))
        found = [check for check in checks if check.name == "agents.max_time"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("agents.max_time", found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_live_entries_do_not_count(self):
        rows = (
            (finished_entry(3600), registry.FINISHED),
            (dict(live_entry(), started_at=NOW - 5 * 3600), registry.LIVE),
        )
        checks = doctor.run_checks(env(registry_rows=rows, max_time_s=3 * 3600.0))
        found = [check for check in checks if check.name == "agents.max_time"]
        self.assertEqual([check.status for check in found], ["ok"])

    def test_reviewer_runs_read_the_worker_limit_without_an_override(self):
        rows = ((reviewer_entry(4 * 3600), registry.FINISHED),)
        checks = doctor.run_checks(env(registry_rows=rows, max_time_s=3 * 3600.0))
        found = [check for check in checks if check.name == "agents.max_time"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertNotIn("agents.reviewer_max_time", names(checks))

    def test_warn_when_a_reviewer_run_outruns_the_reviewer_limit(self):
        rows = ((reviewer_entry(50 * 60), registry.FINISHED),)
        checks = doctor.run_checks(
            env(registry_rows=rows, max_time_s=3 * 3600.0, reviewer_max_time_s=30 * 60.0)
        )
        found = [check for check in checks if check.name == "agents.reviewer_max_time"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("agents.reviewer_max_time", found[0].fix)

    def test_ok_when_reviewer_runs_fit_the_reviewer_limit(self):
        rows = ((reviewer_entry(20 * 60), registry.FINISHED),)
        checks = doctor.run_checks(
            env(registry_rows=rows, max_time_s=3 * 3600.0, reviewer_max_time_s=30 * 60.0)
        )
        found = [check for check in checks if check.name == "agents.reviewer_max_time"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertNotIn("agents.max_time", names(checks))

    def test_each_role_reads_its_own_limit(self):
        rows = (
            (finished_entry(2 * 3600), registry.FINISHED),
            (reviewer_entry(50 * 60), registry.FINISHED),
        )
        checks = doctor.run_checks(
            env(registry_rows=rows, max_time_s=3 * 3600.0, reviewer_max_time_s=30 * 60.0)
        )
        worker = [check for check in checks if check.name == "agents.max_time"]
        reviewing = [check for check in checks if check.name == "agents.reviewer_max_time"]
        self.assertEqual([check.status for check in worker], ["ok"])
        self.assertEqual([check.status for check in reviewing], ["warn"])


class Rendering(unittest.TestCase):
    def test_json_parses_with_schema_version_1(self):
        checks = doctor.run_checks(env(account_problems=("boom",)))
        out = doctor.render(checks, json_mode=True)
        document = json.loads(out)
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(len(document["checks"]), len(checks))
        for row in document["checks"]:
            self.assertEqual(set(row), {"name", "status", "detail", "fix"})

    def test_human_output_marks_each_check_and_shows_fixes(self):
        checks = doctor.run_checks(env(account_problems=("boom",), run=fake_run("Linger=no\n")))
        out = doctor.render(checks, json_mode=False)
        lines = out.splitlines()
        self.assertEqual(len([line for line in lines if line[:1] in "✓!✗"]), len(checks))
        self.assertIn("boom", out)
        self.assertIn('loginctl enable-linger "$USER"', out)

    def test_an_all_ok_report_shows_no_fixes(self):
        out = doctor.render(doctor.run_checks(env()), json_mode=False)
        self.assertNotIn("fix:", out)


class StateDirs(unittest.TestCase):
    def test_missing_dirs_are_created_and_the_probe_is_removed(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        env_map = {
            "KORAPY_STATE": os.path.join(root, "state"),
            "KORAPY_CONFIG": os.path.join(root, "config"),
        }
        self.assertIsNone(doctor.check_state_dirs(env_map))
        leftovers = []
        for base in (env_map["KORAPY_STATE"], env_map["KORAPY_CONFIG"]):
            leftovers += os.listdir(base)
        self.assertEqual(leftovers, [])

    def test_a_file_where_a_dir_belongs_is_an_error(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        blocked = os.path.join(root, "state")
        with open(blocked, "w", encoding="utf-8") as handle:
            handle.write("in the way")
        error = doctor.check_state_dirs(
            {"KORAPY_STATE": blocked, "KORAPY_CONFIG": os.path.join(root, "config")}
        )
        self.assertIsNotNone(error)
        self.assertIn(blocked, error or "")

    def test_a_missing_probe_on_unlink_still_passes(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        env_map = {
            "KORAPY_STATE": os.path.join(root, "state"),
            "KORAPY_CONFIG": os.path.join(root, "config"),
        }
        with mock.patch.object(doctor.os, "unlink", side_effect=FileNotFoundError("gone")):
            self.assertIsNone(doctor.check_state_dirs(env_map))

    def test_new_state_and_config_dirs_are_owner_only(self):
        import stat

        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        env_map = {
            "KORAPY_STATE": os.path.join(root, "state"),
            "KORAPY_CONFIG": os.path.join(root, "config"),
        }
        self.assertIsNone(doctor.check_state_dirs(env_map))
        for base in (env_map["KORAPY_STATE"], env_map["KORAPY_CONFIG"]):
            mode = stat.S_IMODE(os.stat(base).st_mode)
            self.assertEqual(oct(mode), oct(0o700), base)

    def test_a_tui_saved_copy_failure_is_a_failing_row(self):
        checks = doctor.run_checks(env(tui_saved_copy_error="saved-copy dir is writable"))
        failed = [check for check in checks if check.name == "tui-saved-copy"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("saved-copy", failed[0].detail)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_group_writable_state_dir_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(state)
        os.makedirs(config)
        os.chmod(state, 0o775)
        os.chmod(config, 0o700)
        error = doctor.check_state_dirs({"KORAPY_STATE": state, "KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn(state, error or "")

    def test_an_owner_only_state_dir_passes(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(state)
        os.makedirs(config)
        os.chmod(state, 0o700)
        os.chmod(config, 0o700)
        self.assertIsNone(doctor.check_state_dirs({"KORAPY_STATE": state, "KORAPY_CONFIG": config}))

    def test_a_group_writable_shim_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(os.path.join(state, "dispatch"))
        shim = os.path.join(state, "dispatch", "gh")
        with open(shim, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n")
        os.chmod(state, 0o700)
        os.chmod(os.path.join(state, "dispatch"), 0o700)
        os.chmod(config, 0o700) if os.path.exists(config) else None
        os.makedirs(config, exist_ok=True)
        os.chmod(config, 0o700)
        os.chmod(shim, 0o664)
        error = doctor.check_state_dirs({"KORAPY_STATE": state, "KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn("gh", error or "")

    def test_a_broken_policy_registry_fails_instead_of_passing(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(state)
        os.makedirs(config)
        os.chmod(state, 0o700)
        os.chmod(config, 0o700)
        env_map = {"KORAPY_STATE": state, "KORAPY_CONFIG": config}
        with mock.patch.object(
            doctor.projects, "policy_sources", side_effect=RuntimeError("corrupt")
        ):
            error = doctor.check_state_dirs(env_map)
        self.assertIsNotNone(error)
        self.assertIn("policy", error or "")

    def test_a_group_writable_policy_file_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(state)
        os.makedirs(config)
        os.chmod(state, 0o700)
        os.chmod(config, 0o700)
        policy = os.path.join(root, "policy.py")
        with open(policy, "w", encoding="utf-8") as handle:
            handle.write("POLICY = True\n")
        os.chmod(policy, 0o664)
        env_map = {"KORAPY_STATE": state, "KORAPY_CONFIG": config}
        with mock.patch.object(
            doctor.projects,
            "policy_sources",
            return_value=[("blue", "policy:eligible", policy)],
        ):
            error = doctor.check_state_dirs(env_map)
        self.assertIsNotNone(error)
        self.assertIn(policy, error or "")

    def test_a_group_writable_config_dir_fails(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        state = os.path.join(root, "state")
        config = os.path.join(root, "config")
        os.makedirs(state)
        os.makedirs(config)
        os.chmod(state, 0o700)
        os.chmod(config, 0o775)
        error = doctor.check_state_dirs({"KORAPY_STATE": state, "KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn(config, error or "")

    def test_probe_names_carry_the_pid(self):
        seen = []
        real = doctor.paths.atomic_write_text

        def spy(path, text):
            seen.append(path)
            return real(path, text)

        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        env_map = {
            "KORAPY_STATE": os.path.join(root, "state"),
            "KORAPY_CONFIG": os.path.join(root, "config"),
        }
        with mock.patch.object(doctor.paths, "atomic_write_text", side_effect=spy):
            self.assertIsNone(doctor.check_state_dirs(env_map))
        self.assertTrue(seen)
        self.assertTrue(all(str(os.getpid()) in path for path in seen))

    def test_a_failed_umask_is_a_usage_error(self):
        err = io.StringIO()
        with (
            mock.patch.object(cli.os, "umask", side_effect=OSError("denied")),
            redirect_stderr(err),
        ):
            self.assertEqual(cli.main(["doctor"]), 4)
        self.assertIn("umask", err.getvalue())


class SettingsResolution(unittest.TestCase):
    def write(self, directory, name, text):
        with open(os.path.join(directory, name), "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_a_broken_ops_file_is_an_error(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        config = tempfile.mkdtemp(prefix="korapy-doctor-")
        self.write(root, "korapy.toml", "agents = 42\n")
        error = doctor.check_settings(root, {"KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn("korapy.toml", error or "")

    def test_a_clean_host_and_root_resolve(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        config = tempfile.mkdtemp(prefix="korapy-doctor-")
        self.write(
            root,
            "korapy.toml",
            '[profiles.default]\nruntime = "omp"\n'
            "[profiles.default.models.default]\nchain = ['pool/model']\n",
        )
        self.assertIsNone(doctor.check_settings(root, {"KORAPY_CONFIG": config}))

    def test_old_models_and_runtime_keys_are_errors_naming_profiles(self):
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        config = tempfile.mkdtemp(prefix="korapy-doctor-")
        self.write(root, "korapy.toml", "[models.default]\nchain = ['pool/model']\n")
        error = doctor.check_settings(root, {"KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn("profiles", error or "")
        self.write(root, "korapy.toml", '[agents]\nruntime = "omp"\n')
        error = doctor.check_settings(root, {"KORAPY_CONFIG": config})
        self.assertIsNotNone(error)
        self.assertIn("profiles", error or "")


class ProductionGathering(unittest.TestCase):
    def test_a_corrupt_packaged_toml_degrades_to_a_deps_error(self):
        for error in (
            tomllib.TOMLDecodeError("boom", "x=", 0),
            OSError("gone"),
            TypeError("bad entry"),
            KeyError("probe"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ):
            with mock.patch.object(doctor.deps, "load", side_effect=error):
                results, deps_error = doctor.load_dep_results()
            self.assertEqual(results, [])
            self.assertIsNotNone(deps_error)

    def test_a_bad_probe_regex_degrades_to_a_deps_error(self):
        with mock.patch.object(doctor.deps, "check_all", side_effect=re.error("unbalanced")):
            results, deps_error = doctor.load_dep_results()
        self.assertEqual(results, [])
        self.assertIsNotNone(deps_error)

    def test_a_deleted_working_directory_is_a_settings_failure(self):
        here = os.getcwd()
        root = tempfile.mkdtemp(prefix="korapy-doctor-")
        os.chdir(root)
        try:
            os.rmdir(root)
            resolved, error = doctor._production_settings()
        finally:
            os.chdir(here)
        self.assertIsNone(resolved)
        self.assertIsNotNone(error)
        checks = doctor.run_checks(env(settings_error=error))
        failed = [check for check in checks if check.name == "settings"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 1)


class Command(unittest.TestCase):
    def run_verb(self, argv, make_env):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = doctor.run_verb(argv, make_env)
        return code, out.getvalue(), err.getvalue()

    def test_all_ok_exits_zero(self):
        code, out, _ = self.run_verb(["doctor"], lambda: env())
        self.assertEqual(code, 0)
        self.assertIn("accounts", out)

    def test_a_failure_exits_one(self):
        code, _, _ = self.run_verb(["doctor"], lambda: env(account_problems=("boom",)))
        self.assertEqual(code, 1)

    def test_json_flag_prints_a_document(self):
        code, out, _ = self.run_verb(["doctor", "--json"], lambda: env())
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["schema_version"], 1)

    def test_a_bad_flag_is_a_usage_error(self):
        code, _, _ = self.run_verb(["doctor", "--nope"], lambda: env())
        self.assertEqual(code, 4)

    def test_the_top_level_parser_knows_doctor(self):
        args = cli.build_parser().parse_args(["doctor", "--json"])
        self.assertTrue(args.json)
        self.assertIs(args.func.func, doctor.cmd_doctor)


class FailClosed(unittest.TestCase):
    def test_a_hung_loginctl_fails_with_exit_3(self):
        def run(argv):
            raise subprocess.TimeoutExpired(argv, 10)

        checks = doctor.run_checks(env(run=run))
        failed = [check for check in checks if check.name == "linger"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_an_invalid_prefix_is_a_failing_row_not_a_crash(self):
        def list_fn(prefix):
            raise units.UnitsError("unit prefix 'bad prefix!' must be letters")

        checks = doctor.run_checks(env(list_fn=list_fn))
        failed = [check for check in checks if check.name == "user-manager"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("bad prefix", failed[0].detail)

    def test_an_invalid_prefix_names_the_setting_and_exits_1(self):
        def list_fn(prefix):
            raise units.UnitsError("unit prefix 'bad prefix!' must be letters")

        checks = doctor.run_checks(env(list_fn=list_fn))
        failed = [check for check in checks if check.name == "user-manager"]
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertIn("agents.unit_prefix", failed[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_reader_failure_without_names_keeps_the_bare_check_name(self):
        checks = doctor.run_checks(env(reader_errors=(("", "", "boom"),)))
        failed = [check for check in checks if "quota-readers" in check.name]
        self.assertEqual([check.name for check in failed], ["quota-readers"])
        self.assertEqual([check.status for check in failed], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_registry_listing_failure_fails(self):
        checks = doctor.run_checks(env(registry_error="state is gone"))
        found = [check for check in checks if check.name == "registry"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("gone", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_combined_failures_prefer_exit_3_when_the_bus_is_gone(self):
        checks = doctor.run_checks(
            env(
                account_problems=("boom",),
                run=fake_run(error=OSError("no bus")),
            )
        )
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_exit_codes_agree_with_the_cli(self):
        self.assertEqual(
            (doctor.OK, doctor.UNREACHABLE, doctor.USAGE),
            (cli.OK, cli.UNREACHABLE, cli.USAGE),
        )


class MergeAutoRows(unittest.TestCase):
    def test_no_reading_means_no_merge_auto_rows(self):
        self.assertNotIn("merge-auto:blue", names(doctor.run_checks(env(merge_auto_sites=None))))

    def test_projects_with_auto_merge_off_report_nothing(self):
        checks = doctor.run_checks(env(merge_auto_sites=(doctor.MergeAutoSite("blue", False),)))
        self.assertEqual([check for check in checks if "merge-auto" in check.name], [])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_an_opted_in_project_warns_without_failing(self):
        checks = doctor.run_checks(
            env(
                merge_auto_sites=(
                    doctor.MergeAutoSite("blue", True),
                    doctor.MergeAutoSite("green", False),
                )
            )
        )
        found = [check for check in checks if check.name.startswith("merge-auto")]
        self.assertEqual(
            [(check.name, check.status) for check in found], [("merge-auto:blue", "warn")]
        )
        self.assertIn("merge.auto = true", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)


class DriveRows(unittest.TestCase):
    def test_no_reading_means_no_drive_rows(self):
        self.assertEqual(
            names(doctor.run_checks(env())),
            [
                "deps",
                "accounts",
                "settings",
                "state-dir",
                "tui-saved-copy",
                "linger",
                "user-manager",
                "quota-readers",
                "registry",
                "prompts",
            ],
        )

    def test_an_enabled_timer_is_ok(self):
        checks = doctor.run_checks(env(timer_state="enabled"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertIn("korapy-drive.timer", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_missing_timer_warns_with_the_install_command(self):
        checks = doctor.run_checks(env(timer_state="missing"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("korapy drive install-timer", found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_disabled_timer_warns_with_the_install_command(self):
        checks = doctor.run_checks(env(timer_state="disabled"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("korapy drive install-timer", found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_masked_timer_warns_with_the_unmask_command(self):
        checks = doctor.run_checks(env(timer_state="masked"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("unmask", found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_an_unreachable_timer_fails_with_exit_3(self):
        checks = doctor.run_checks(env(timer_state="unreachable: no bus"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 3)

    def test_a_stale_service_warns_with_the_reinstall_command(self):
        stale = (
            "the installed korapy-drive.service predates the failure reporter "
            "(no OnFailure=korapy-drive-fail.service)"
        )
        checks = doctor.run_checks(env(timer_state="enabled", drive_unit_stale=stale))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["ok", "warn"])
        self.assertEqual(found[1].detail, stale)
        self.assertIn("korapy drive install-timer", found[1].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_stale_service_warns_beside_a_disabled_timer(self):
        checks = doctor.run_checks(
            env(timer_state="disabled", drive_unit_stale="the installed service is stale")
        )
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["warn", "warn"])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_fresh_service_adds_no_warning(self):
        checks = doctor.run_checks(env(timer_state="enabled"))
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual(len(found), 1)

    def test_no_stale_reading_warns_nothing_on_a_missing_timer(self):
        checks = doctor.run_checks(
            env(timer_state="missing", drive_unit_stale="the installed service is stale")
        )
        found = [check for check in checks if check.name == "drive-timer"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertNotIn("stale", found[0].detail)

    def test_no_project_problems_is_an_ok_row(self):
        checks = doctor.run_checks(env(project_problems=()))
        found = [check for check in checks if check.name == "drive-projects"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_bad_registration_fails_naming_the_file(self):
        checks = doctor.run_checks(
            env(project_problems=("config/projects.d/blue.toml: cannot read the registration",))
        )
        found = [check for check in checks if check.name == "drive-projects"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("blue.toml", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_an_unreadable_policy_module_fails_naming_the_project(self):
        checks = doctor.run_checks(
            env(
                project_problems=(
                    "project blue: eligibility 'blue_policy:eligible' does not import: boom",
                )
            )
        )
        found = [check for check in checks if check.name == "drive-projects"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("blue", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_drive_rows_come_after_the_manager_row(self):
        checks = doctor.run_checks(env(timer_state="enabled", project_problems=()))
        ordered = names(checks)
        self.assertLess(ordered.index("user-manager"), ordered.index("drive-timer"))
        self.assertLess(ordered.index("drive-timer"), ordered.index("drive-projects"))

    def test_an_ok_row_names_each_loaded_policy_file(self):
        checks = doctor.run_checks(
            env(
                project_problems=(),
                project_policies=(
                    ("blue", "blue_policy:eligible", "/srv/ops/blue/blue_policy.py"),
                    ("green", "green_policy:eligible", "/srv/ops/green/green_policy.py"),
                ),
            )
        )
        found = [check for check in checks if check.name == "drive-projects"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertIn("blue", found[0].detail)
        self.assertIn("blue_policy:eligible", found[0].detail)
        self.assertIn("/srv/ops/blue/blue_policy.py", found[0].detail)
        self.assertIn("green", found[0].detail)
        self.assertIn("/srv/ops/green/green_policy.py", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_an_ok_row_without_a_policy_reading_stays_generic(self):
        checks = doctor.run_checks(env(project_problems=()))
        found = [check for check in checks if check.name == "drive-projects"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertIn("every policy entry resolves", found[0].detail)

    def test_no_operator_reading_means_no_operator_row(self):
        self.assertNotIn("drive-operators", names(doctor.run_checks(env())))

    def test_matching_operators_is_an_ok_row(self):
        checks = doctor.run_checks(env(operator_problems=()))
        found = [check for check in checks if check.name == "drive-operators"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_tracker_operator_disagreement_fails_naming_both_projects(self):
        checks = doctor.run_checks(
            env(
                operator_problems=(
                    'tracker repo "acme/app" lists different operators in projects '
                    '"blue" and "green": make tracker.operators agree',
                )
            )
        )
        found = [check for check in checks if check.name == "drive-operators"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("blue", found[0].detail)
        self.assertIn("green", found[0].detail)
        self.assertIn("acme/app", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def _ops_registry(self, specs):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-doctor-ops-"))
        config = os.path.join(tmp, "config")
        os.makedirs(os.path.join(config, "projects.d"))
        for name, operators in specs:
            ops = os.path.join(tmp, f"ops-{name}")
            os.makedirs(ops)
            rendered = "[" + ", ".join(f'"{login}"' for login in operators) + "]"
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write(
                    '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n'
                    f"tracker.operators = {rendered}\n"
                )
            with open(
                os.path.join(config, "projects.d", f"{name}.toml"), "w", encoding="utf-8"
            ) as handle:
                handle.write(f'name = "{name}"\nunit_prefix = "{name}-agent"\nroot = "{ops}"\n')
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        return tmp, mock.patch.dict(os.environ, dict(kept, KORAPY_CONFIG=config), clear=True)

    def test_load_operator_problems_accepts_one_tracker_with_matching_operators(self):
        _, patched = self._ops_registry([("blue", ["bot"]), ("green", ["bot"])])
        with patched:
            self.assertEqual(doctor.load_operator_problems(git=_quiet_git), [])

    def test_load_operator_problems_reports_a_tracker_with_clashing_operators(self):
        _, patched = self._ops_registry([("blue", ["bot"]), ("green", ["other"])])
        with patched:
            problems = doctor.load_operator_problems(git=_quiet_git)
        self.assertEqual(len(problems or ()), 1)
        assert problems is not None
        self.assertIn("blue", problems[0])
        self.assertIn("green", problems[0])
        self.assertIn("acme/app", problems[0])

    def test_no_hold_label_reading_means_no_hold_label_row(self):
        self.assertNotIn("drive-hold-labels", names(doctor.run_checks(env())))

    def test_matching_hold_labels_is_an_ok_row(self):
        checks = doctor.run_checks(env(hold_label_problems=()))
        found = [check for check in checks if check.name == "drive-hold-labels"]
        self.assertEqual([check.status for check in found], ["ok"])
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_tracker_hold_label_disagreement_fails_naming_both_values(self):
        checks = doctor.run_checks(
            env(
                hold_label_problems=(
                    'tracker repo "acme/app" uses different board.hold_label values '
                    'in projects "blue" ("paused") and "green" ("hold"): '
                    "make board.hold_label agree",
                )
            )
        )
        found = [check for check in checks if check.name == "drive-hold-labels"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("blue", found[0].detail)
        self.assertIn("green", found[0].detail)
        self.assertIn("acme/app", found[0].detail)
        self.assertIn("paused", found[0].detail)
        self.assertIn("hold", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def _hold_registry(self, specs):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-doctor-hold-"))
        config = os.path.join(tmp, "config")
        os.makedirs(os.path.join(config, "projects.d"))
        for name, hold_label in specs:
            ops = os.path.join(tmp, f"ops-{name}")
            os.makedirs(ops)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write(
                    '[[repo]]\nname = "app"\ntracker.repo = "acme/app"\n\n[repo.board]\n'
                    f'hold_label = "{hold_label}"\n'
                )
            with open(
                os.path.join(config, "projects.d", f"{name}.toml"), "w", encoding="utf-8"
            ) as handle:
                handle.write(f'name = "{name}"\nunit_prefix = "{name}-agent"\nroot = "{ops}"\n')
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        return tmp, mock.patch.dict(os.environ, dict(kept, KORAPY_CONFIG=config), clear=True)

    def test_load_hold_label_problems_accepts_matching_labels(self):
        _, patched = self._hold_registry([("blue", "paused"), ("green", "paused")])
        with patched:
            self.assertEqual(doctor.load_hold_label_problems(git=_quiet_git), [])

    def test_load_hold_label_problems_reports_clashing_labels(self):
        _, patched = self._hold_registry([("blue", "paused"), ("green", "hold")])
        with patched:
            problems = doctor.load_hold_label_problems(git=_quiet_git)
        self.assertEqual(len(problems or ()), 1)
        assert problems is not None
        self.assertIn("blue", problems[0])
        self.assertIn("green", problems[0])
        self.assertIn("acme/app", problems[0])
        self.assertIn("paused", problems[0])
        self.assertIn("hold", problems[0])

    def test_load_worker_stalled_hold_labels_reads_each_repo_label(self):
        _, patched = self._hold_registry([("blue", "paused")])
        with patched:
            self.assertEqual(
                doctor.load_worker_stalled_hold_labels(git=_quiet_git),
                {"acme/app": "paused"},
            )

    def test_load_worker_stalled_hold_labels_marks_a_clash(self):
        _, patched = self._hold_registry([("blue", "paused"), ("green", "hold")])
        with patched:
            self.assertEqual(
                doctor.load_worker_stalled_hold_labels(git=_quiet_git),
                {"acme/app": None},
            )

    def test_load_project_policies_reports_each_resolving_entry(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-doctor-policies-"))
        ops = os.path.join(tmp, "ops")
        os.makedirs(ops)
        expected = os.path.join(ops, "blue_policy.py")
        with open(expected, "w", encoding="utf-8") as handle:
            handle.write("def eligible(rows, *, now):\n    return []\n")
        config = os.path.join(tmp, "config")
        os.makedirs(os.path.join(config, "projects.d"))
        with open(os.path.join(config, "projects.d", "blue.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                'name = "blue"\nunit_prefix = "blue-agent"\n'
                f'root = "{ops}"\n'
                'eligibility = "blue_policy:eligible"\n'
            )
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        with mock.patch.dict(os.environ, dict(kept, KORAPY_CONFIG=config), clear=True):
            try:
                self.assertEqual(
                    doctor.load_project_policies(),
                    [("blue", "blue_policy:eligible", expected)],
                )
            finally:
                sys.modules.pop("blue_policy", None)

    def test_load_project_report_imports_each_policy_once(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="korapy-doctor-report-"))
        ops = os.path.join(tmp, "ops")
        os.makedirs(ops)
        marker = os.path.join(tmp, "imports.log")
        expected = os.path.join(ops, "blue_policy.py")
        with open(expected, "w", encoding="utf-8") as handle:
            handle.write(
                f"with open({marker!r}, 'a', encoding='utf-8') as handle:\n"
                "    handle.write('imported\\n')\n"
                "def eligible(rows, *, now):\n"
                "    return []\n"
            )
        config = os.path.join(tmp, "config")
        os.makedirs(os.path.join(config, "projects.d"))
        with open(os.path.join(config, "projects.d", "blue.toml"), "w", encoding="utf-8") as handle:
            handle.write(
                'name = "blue"\nunit_prefix = "blue-agent"\n'
                f'root = "{ops}"\n'
                'eligibility = "blue_policy:eligible"\n'
            )
        kept = {k: v for k, v in os.environ.items() if not k.startswith("KORAPY_")}
        with mock.patch.dict(os.environ, dict(kept, KORAPY_CONFIG=config), clear=True):
            try:
                problems, sources = doctor.load_project_report()
            finally:
                sys.modules.pop("blue_policy", None)
        self.assertEqual(problems, [])
        self.assertEqual(sources, [("blue", "blue_policy:eligible", expected)])
        with open(marker, encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "imported\n")


class DayCapHardPauseWiring(unittest.TestCase):
    """The day-cap reading resolves the hard pause file like the snapshot does."""

    def test_day_cap_status_reads_the_hard_pause_path(self):
        from korapy import drivestate

        seen = {}

        def fake_status(**kwargs):
            seen.update(kwargs)
            return {"skipped_by_reason": {}}

        with (
            mock.patch.object(drivestate, "drive_status", side_effect=fake_status),
            mock.patch.object(drivestate, "read_day_count", return_value=0),
        ):
            got = doctor.load_day_cap_view({"drive.max_starts_per_day": 50})
        self.assertEqual(got, {"used": 0, "cap": 50, "held": 0})
        self.assertIn("hard_pause_path", seen)
        self.assertEqual(seen["hard_pause_path"], drivestate.hard_pause_path())


HUB_URL = "http://host-1:8080"


def hub_env(**overrides):
    fields = {
        "hub_url": HUB_URL,
        "hub_auth": doctor.HubAuth("ok", "the token is present"),
        "hub_probe": doctor.HubProbe("ok", "the hub answers", hub_api=1, hub_schema=1),
    }
    fields.update(overrides)
    return env(**fields)


class HubRows(unittest.TestCase):
    def test_single_host_carries_no_hub_rows(self):
        checks = doctor.run_checks(env())
        ordered = names(checks)
        self.assertNotIn("hub", ordered)
        self.assertNotIn("hub-token", ordered)

    def test_configured_hub_with_no_readings_carries_no_hub_rows(self):
        checks = doctor.run_checks(env(hub_url=HUB_URL))
        ordered = names(checks)
        self.assertNotIn("hub", ordered)
        self.assertNotIn("hub-token", ordered)

    def test_healthy_hub_is_two_ok_rows(self):
        checks = doctor.run_checks(hub_env())
        rows = {check.name: check for check in checks if check.name.startswith("hub")}
        self.assertEqual(
            {name: row.status for name, row in rows.items()},
            {"hub": "ok", "hub-token": "ok"},
        )
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unreachable_hub_warns_and_keeps_exit_zero(self):
        checks = doctor.run_checks(
            hub_env(hub_probe=doctor.HubProbe("unreachable", "connection refused"))
        )
        found = [check for check in checks if check.name == "hub"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("refused", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_refused_token_fails(self):
        checks = doctor.run_checks(
            hub_env(hub_probe=doctor.HubProbe("unauthorized", "hub refused the token"))
        )
        found = [check for check in checks if check.name == "hub"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_version_mismatch_fails_naming_both_versions(self):
        checks = doctor.run_checks(
            hub_env(
                hub_probe=doctor.HubProbe(
                    "version-mismatch",
                    "hub speaks api 0, this host speaks api 1",
                    hub_api=0,
                    hub_schema=1,
                )
            )
        )
        found = [check for check in checks if check.name == "hub"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertIn("api 0", found[0].detail)
        self.assertIn("api 1", found[0].detail)
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_missing_token_fails_naming_the_fix(self):
        checks = doctor.run_checks(hub_env(hub_auth=doctor.HubAuth("missing", "no token")))
        found = [check for check in checks if check.name == "hub-token"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertTrue(found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_bad_token_fails(self):
        checks = doctor.run_checks(hub_env(hub_auth=doctor.HubAuth("bad", "the token is empty")))
        found = [check for check in checks if check.name == "hub-token"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_hub_rows_come_last(self):
        checks = doctor.run_checks(hub_env(disk="ok"))
        ordered = names(checks)
        self.assertLess(ordered.index("disk"), ordered.index("hub-token"))
        self.assertLess(ordered.index("hub-token"), ordered.index("hub"))

    def test_hub_probe_is_data_never_a_callable(self):
        probe = doctor.HubProbe("ok", "the hub answers", hub_api=1, hub_schema=1)
        self.assertFalse(callable(probe))
        checks = doctor.run_checks(hub_env(hub_probe=probe))
        self.assertTrue(any(check.name == "hub" for check in checks))


class ProductionHubGathering(unittest.TestCase):
    def test_no_url_means_no_readings(self):
        self.assertIsNone(doctor.load_hub_auth(None))
        self.assertIsNone(doctor.load_hub_auth(""))
        self.assertIsNone(doctor.load_hub_probe(None, None))
        self.assertIsNone(doctor.load_hub_probe("", None))
        with tempfile.TemporaryDirectory(prefix="korapy-hub-auth-") as config:
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": config}):
                self.assertIsNone(doctor.read_hub_token())

    def test_missing_token_file_is_missing(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hub-auth-") as config:
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": config}):
                auth = doctor.load_hub_auth(HUB_URL)
                self.assertIsNotNone(auth)
                assert auth is not None
                self.assertEqual(auth.status, "missing")
                self.assertIn("hub-token", auth.detail)
                self.assertIsNone(doctor.read_hub_token())

    def test_owner_only_token_file_is_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hub-auth-") as config:
            path = os.path.join(config, "hub-token")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("s3cret\n")
            os.chmod(path, 0o600)
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": config}):
                auth = doctor.load_hub_auth(HUB_URL)
                self.assertIsNotNone(auth)
                assert auth is not None
                self.assertEqual(auth.status, "ok")
                self.assertEqual(doctor.read_hub_token(), "s3cret")

    def test_group_readable_token_file_is_bad(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hub-auth-") as config:
            path = os.path.join(config, "hub-token")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("s3cret\n")
            os.chmod(path, 0o640)
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": config}):
                auth = doctor.load_hub_auth(HUB_URL)
                self.assertIsNotNone(auth)
                assert auth is not None
                self.assertEqual(auth.status, "bad")

    def test_empty_token_file_is_bad(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hub-auth-") as config:
            path = os.path.join(config, "hub-token")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("\n")
            os.chmod(path, 0o600)
            with mock.patch.dict(os.environ, {"KORAPY_CONFIG": config}):
                auth = doctor.load_hub_auth(HUB_URL)
                self.assertIsNotNone(auth)
                assert auth is not None
                self.assertEqual(auth.status, "bad")
                self.assertIsNone(doctor.read_hub_token())

    def test_probe_of_a_live_loopback_hub_is_ok_with_versions(self):
        import threading

        from korapy import hub

        with tempfile.TemporaryDirectory(prefix="korapy-hub-probe-") as state:
            db = os.path.join(state, "hub.sqlite")
            store = hub.open_db(db)
            store.close()
            server = hub.make_server("127.0.0.1", 0, db)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join, 10)
            self.addCleanup(server.shutdown)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            probe = doctor.load_hub_probe(url, None)
            self.assertIsNotNone(probe)
            assert probe is not None
            self.assertEqual(probe.status, "ok")
            self.assertEqual((probe.hub_api, probe.hub_schema), (hub.HUB_API, hub.SCHEMA_VERSION))

    def test_probe_of_a_closed_loopback_port_is_unreachable(self):
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as holder:
            holder.bind(("127.0.0.1", 0))
            port = holder.getsockname()[1]
        probe = doctor.load_hub_probe(f"http://127.0.0.1:{port}", None)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.status, "unreachable")
        self.assertTrue(probe.detail)

    def test_typed_404_refusal_maps_to_version_mismatch(self):
        import urllib.error
        from email.message import Message

        from korapy import hub

        body = json.dumps(
            {
                "api": hub.HUB_API - 1,
                "schema_version": hub.SCHEMA_VERSION,
                "error": f"unsupported hub api {hub.HUB_API - 1}:"
                f" this hub serves api {hub.HUB_API}",
            }
        ).encode("utf-8")
        refused = urllib.error.HTTPError(
            HUB_URL + "/v1/version", 404, "Not Found", Message(), io.BytesIO(body)
        )
        with mock.patch("urllib.request.urlopen", side_effect=refused):
            probe = doctor.load_hub_probe(HUB_URL, None)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.status, "version-mismatch")
        self.assertIn(str(hub.HUB_API - 1), probe.detail)
        self.assertIn(str(hub.HUB_API), probe.detail)
        self.assertEqual((probe.hub_api, probe.hub_schema), (hub.HUB_API - 1, hub.SCHEMA_VERSION))
        checks = doctor.run_checks(hub_env(hub_probe=probe))
        found = [check for check in checks if check.name == "hub"]
        self.assertEqual([check.status for check in found], ["fail"])
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_bare_404_without_a_typed_body_stays_unreachable(self):
        import urllib.error
        from email.message import Message

        for raw in (b"", b"not json", None):
            with self.subTest(raw=raw):
                fp = None if raw is None else io.BytesIO(raw)
                bare = urllib.error.HTTPError(
                    HUB_URL + "/v1/version", 404, "Not Found", Message(), fp
                )
                with mock.patch("urllib.request.urlopen", side_effect=bare):
                    probe = doctor.load_hub_probe(HUB_URL, None)
                self.assertIsNotNone(probe)
                assert probe is not None
                self.assertEqual(probe.status, "unreachable")
                self.assertIn("404", probe.detail)

    def test_a_refused_probe_closes_the_error_response(self):
        """An `HTTPError` owns a temp-file wrapper: leaking it warns at GC."""
        import urllib.error
        from email.message import Message

        for code in (401, 404, 500):
            with self.subTest(code=code):
                fp = io.BytesIO(b"{}")
                refused = urllib.error.HTTPError(
                    HUB_URL + "/v1/version", code, "Not Found", Message(), fp
                )
                with mock.patch("urllib.request.urlopen", side_effect=refused):
                    doctor.load_hub_probe(HUB_URL, None)
                self.assertTrue(fp.closed, f"HTTP {code} response left open")

    def test_a_probe_survives_an_error_that_cannot_close(self):
        """A close failure stays report data, never a traceback."""
        import urllib.error
        from email.message import Message

        fp = io.BytesIO(b"{}")
        refused = urllib.error.HTTPError(HUB_URL + "/v1/version", 500, "Not Found", Message(), fp)
        really_close = refused.close
        refused.close = mock.Mock(side_effect=OSError("no fd to close"))
        with mock.patch("urllib.request.urlopen", side_effect=refused):
            probe = doctor.load_hub_probe(HUB_URL, None)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.status, "unreachable")
        self.assertIn("500", probe.detail)
        # Unclosed, the error would warn on the stderr of some later test.
        really_close()
        self.assertTrue(fp.closed)

    def test_probe_never_logs_the_token(self):
        import threading

        from korapy import hub

        with tempfile.TemporaryDirectory(prefix="korapy-hub-probe-") as state:
            db = os.path.join(state, "hub.sqlite")
            store = hub.open_db(db)
            token = hub.add_host(store, "host-1")
            store.close()
            server = hub.make_server("127.0.0.1", 0, db)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join, 10)
            self.addCleanup(server.shutdown)
            url = f"http://127.0.0.1:{server.server_address[1]}"
            import logging

            records: list[str] = []

            class Capture(logging.Handler):
                def emit(self, record: logging.LogRecord) -> None:
                    records.append(record.getMessage())

            logger = logging.getLogger("korapy.hub")
            capture = Capture()
            logger.addHandler(capture)
            level = logger.level
            logger.setLevel(logging.DEBUG)
            try:
                probe = doctor.load_hub_probe(url, token)
            finally:
                logger.setLevel(level)
                logger.removeHandler(capture)
            self.assertIsNotNone(probe)
            assert probe is not None
            self.assertEqual(probe.status, "ok")
            self.assertFalse(any(token in line for line in records))
            self.assertNotIn(token, probe.detail)


class QuotaFreshness(unittest.TestCase):
    T0 = 1_800_000_000.0

    def view(self, providers):
        return {"now": self.T0, "providers": providers}

    def entry(self, **fields):
        values = {
            "state": "ok",
            "windows": {"weekly": {"used_pct": 10.0, "resets_at": None}},
            "read_at": self.T0,
            "stale": False,
            "stale_reason": None,
            "mark": None,
            "reader": "fake:provider-a",
            "error": None,
        }
        values.update(fields)
        return values

    def test_no_quota_view_means_no_quota_rows(self):
        checks = doctor.run_checks(env())
        self.assertEqual([check.name for check in checks if check.name.startswith("quota:")], [])

    def test_a_fresh_reading_is_an_ok_row_with_its_age(self):
        checks = doctor.run_checks(env(quota_view=self.view({"provider-a": self.entry()})))
        rows = [check for check in checks if check.name == "quota:provider-a"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "ok")
        self.assertIn("just now", rows[0].detail)

    def test_a_too_old_reading_warns_with_its_reason(self):
        entry = self.entry(
            state="unknown", stale=True, stale_reason="too old", read_at=self.T0 - 10
        )
        checks = doctor.run_checks(env(quota_view=self.view({"provider-a": entry})))
        rows = [check for check in checks if check.name == "quota:provider-a"]
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("too old", rows[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_missing_reading_warns_that_it_never_ran(self):
        entry = self.entry(state="unknown", stale=True, stale_reason="never ran", read_at=None)
        checks = doctor.run_checks(env(quota_view=self.view({"provider-a": entry})))
        rows = [check for check in checks if check.name == "quota:provider-a"]
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("never ran", rows[0].detail)

    def test_a_failed_reading_warns_with_the_error(self):
        entry = self.entry(
            state="unknown",
            stale=True,
            stale_reason="reader failed",
            read_at=self.T0 - 60,
            error="boom",
        )
        checks = doctor.run_checks(env(quota_view=self.view({"provider-a": entry})))
        rows = [check for check in checks if check.name == "quota:provider-a"]
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("reader failed", rows[0].detail)
        self.assertIn("boom", rows[0].detail)

    def test_an_unreadable_ledger_is_one_warn_row(self):
        checks = doctor.run_checks(env(quota_view=ValueError("ledger gone")))
        rows = [check for check in checks if check.name == "quota"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("ledger gone", rows[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)


class DrivePassTest(unittest.TestCase):
    """The `drive-pass` row: quiet unless a pass started with no end past the timeout."""

    T0 = 1_800_000_000.0

    def test_no_reading_carries_no_row(self):
        checks = doctor.run_checks(env(), now=self.T0)
        self.assertNotIn("drive-pass", names(checks))

    def test_a_finished_pass_is_quiet(self):
        checks = doctor.run_checks(env(pass_view={"pending_since": None}), now=self.T0)
        self.assertNotIn("drive-pass", names(checks))

    def test_a_fresh_unfinished_pass_is_quiet(self):
        checks = doctor.run_checks(env(pass_view={"pending_since": self.T0 - 60}), now=self.T0)
        self.assertNotIn("drive-pass", names(checks))

    def test_a_stale_unfinished_pass_warns_naming_the_fix(self):
        checks = doctor.run_checks(env(pass_view={"pending_since": self.T0 - 3600}), now=self.T0)
        found = [check for check in checks if check.name == "drive-pass"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("korapy drive", found[0].fix)
        self.assertEqual(doctor.exit_code(checks), 0)


class BranchUnknownTest(unittest.TestCase):
    """The `drive-branches` row: warn while a repo has no CI signal."""

    T0 = 1_800_000_000.0

    def test_no_reading_carries_no_row(self):
        self.assertNotIn("drive-branches", names(doctor.run_checks(env(), now=self.T0)))

    def test_no_unknown_repos_is_quiet(self):
        view = {"pending_since": None, "unknown_branches": []}
        self.assertNotIn(
            "drive-branches", names(doctor.run_checks(env(pass_view=view), now=self.T0))
        )

    def test_unknown_repos_warn_naming_each_repo(self):
        view = {"pending_since": None, "unknown_branches": ["acme/app", "acme/other"]}
        checks = doctor.run_checks(env(pass_view=view), now=self.T0)
        found = [check for check in checks if check.name == "drive-branches"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("no signal on the default branch", found[0].detail)
        self.assertIn("acme/app", found[0].detail)
        self.assertIn("acme/other", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_malformed_unknown_list_carries_no_row(self):
        view = {"pending_since": None, "unknown_branches": "acme/app"}
        self.assertNotIn(
            "drive-branches", names(doctor.run_checks(env(pass_view=view), now=self.T0))
        )

    def test_running_repos_warn_naming_each_repo(self):
        view = {"pending_since": None, "unknown_branches": [], "running_branches": ["acme/app"]}
        checks = doctor.run_checks(env(pass_view=view), now=self.T0)
        found = [check for check in checks if check.name == "drive-branches"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("still running", found[0].detail)
        self.assertIn("acme/app", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_running_and_unknown_combine_in_one_row(self):
        view = {
            "pending_since": None,
            "unknown_branches": ["acme/other"],
            "running_branches": ["acme/app"],
        }
        checks = doctor.run_checks(env(pass_view=view), now=self.T0)
        found = [check for check in checks if check.name == "drive-branches"]
        self.assertEqual(len(found), 1)
        self.assertIn("no signal on the default branch", found[0].detail)
        self.assertIn("still running", found[0].detail)

    def test_a_malformed_running_list_carries_no_row(self):
        view = {"pending_since": None, "unknown_branches": [], "running_branches": "acme/app"}
        self.assertNotIn(
            "drive-branches", names(doctor.run_checks(env(pass_view=view), now=self.T0))
        )

    def test_a_malformed_unknown_list_keeps_the_running_row(self):
        view = {
            "pending_since": None,
            "unknown_branches": "acme/app",
            "running_branches": ["acme/other"],
        }
        checks = doctor.run_checks(env(pass_view=view), now=self.T0)
        found = [check for check in checks if check.name == "drive-branches"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("still running", found[0].detail)
        self.assertIn("acme/other", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_malformed_running_list_keeps_the_unknown_row(self):
        view = {
            "pending_since": None,
            "unknown_branches": ["acme/app"],
            "running_branches": "acme/other",
        }
        checks = doctor.run_checks(env(pass_view=view), now=self.T0)
        found = [check for check in checks if check.name == "drive-branches"]
        self.assertEqual([check.status for check in found], ["warn"])
        self.assertIn("no signal on the default branch", found[0].detail)
        self.assertIn("acme/app", found[0].detail)
        self.assertEqual(doctor.exit_code(checks), 0)


class LoadPassViewTest(unittest.TestCase):
    """`load_pass_view` reads the last unfinished pass off the journal."""

    T0 = 1_800_000_000.0

    def view(self, lines=None, missing=False):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-pass-view-")
        self.addCleanup(tmp.cleanup)
        journal = os.path.join(tmp.name, "journal.jsonl")
        if not missing:
            with open(journal, "w", encoding="utf-8") as handle:
                handle.write("".join(line + "\n" for line in (lines or ())))
        with mock.patch.object(doctor.drivestate, "journal_path", return_value=journal):
            return doctor.load_pass_view()

    def test_a_missing_journal_is_no_reading(self):
        self.assertIsNone(self.view(missing=True))

    def test_a_finished_journal_has_no_pending_pass(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps({"event": "pass_end", "at": self.T0 - 500, "exit": 0}),
                ]
            ),
            {"pending_since": None, "unknown_branches": [], "running_branches": []},
        )

    def test_two_starts_with_no_end_leave_the_latest_pending(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    "not json",
                    "",
                    json.dumps({"event": "pass_start", "at": self.T0 - 100}),
                ]
            ),
            {"pending_since": float(self.T0 - 100), "unknown_branches": [], "running_branches": []},
        )

    def test_a_corrupt_pass_end_does_not_clear_the_pending_pass(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps({"event": "pass_end"}),
                ]
            ),
            {"pending_since": float(self.T0 - 900), "unknown_branches": [], "running_branches": []},
        )

    def test_the_last_branch_running_event_names_the_repos(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps(
                        {"event": "branch_running", "repos": ["acme/old"], "at": self.T0 - 800}
                    ),
                    json.dumps(
                        {"event": "branch_running", "repos": ["acme/app"], "at": self.T0 - 100}
                    ),
                    json.dumps({"event": "pass_end", "at": self.T0 - 50, "exit": 0}),
                ]
            ),
            {"pending_since": None, "unknown_branches": [], "running_branches": ["acme/app"]},
        )

    def test_an_empty_branch_running_list_clears_the_repos(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps(
                        {"event": "branch_running", "repos": ["acme/app"], "at": self.T0 - 800}
                    ),
                    json.dumps({"event": "branch_running", "repos": [], "at": self.T0 - 100}),
                ]
            ),
            {"pending_since": None, "unknown_branches": [], "running_branches": []},
        )

    def test_a_malformed_branch_running_event_keeps_the_last_reading(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps(
                        {"event": "branch_running", "repos": ["acme/app"], "at": self.T0 - 800}
                    ),
                    json.dumps(
                        {"event": "branch_running", "repos": "acme/app", "at": self.T0 - 100}
                    ),
                ]
            ),
            {
                "pending_since": float(self.T0 - 900),
                "unknown_branches": [],
                "running_branches": ["acme/app"],
            },
        )

    def test_the_last_branch_unknown_event_names_the_repos(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps(
                        {"event": "branch_unknown", "repos": ["acme/old"], "at": self.T0 - 800}
                    ),
                    json.dumps(
                        {"event": "branch_unknown", "repos": ["acme/app"], "at": self.T0 - 100}
                    ),
                    json.dumps({"event": "pass_end", "at": self.T0 - 50, "exit": 0}),
                ]
            ),
            {"pending_since": None, "unknown_branches": ["acme/app"], "running_branches": []},
        )

    def test_an_empty_branch_unknown_list_clears_the_repos(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps(
                        {"event": "branch_unknown", "repos": ["acme/app"], "at": self.T0 - 800}
                    ),
                    json.dumps({"event": "branch_unknown", "repos": [], "at": self.T0 - 100}),
                ]
            ),
            {"pending_since": None, "unknown_branches": [], "running_branches": []},
        )

    def test_a_malformed_branch_unknown_event_keeps_the_last_reading(self):
        self.assertEqual(
            self.view(
                [
                    json.dumps({"event": "pass_start", "at": self.T0 - 900}),
                    json.dumps(
                        {"event": "branch_unknown", "repos": ["acme/app"], "at": self.T0 - 800}
                    ),
                    json.dumps(
                        {"event": "branch_unknown", "repos": "acme/app", "at": self.T0 - 100}
                    ),
                ]
            ),
            {
                "pending_since": float(self.T0 - 900),
                "unknown_branches": ["acme/app"],
                "running_branches": [],
            },
        )


class TransportRow(unittest.TestCase):
    def test_no_reading_carries_no_row(self):
        self.assertNotIn("github-transport", names(doctor.run_checks(env())))

    def test_http_names_the_stdlib_transport(self):
        checks = doctor.run_checks(env(github_transport="http"))
        rows = {check.name: check for check in checks}
        self.assertEqual(rows["github-transport"].status, "ok")
        self.assertIn("stdlib", rows["github-transport"].detail)

    def test_gh_names_the_fallback(self):
        checks = doctor.run_checks(env(github_transport="gh"))
        rows = {check.name: check for check in checks}
        self.assertEqual(rows["github-transport"].status, "ok")
        self.assertIn("gh subprocess", rows["github-transport"].detail)


def merge_setup(**overrides):
    fields = {
        "driver_value": mergesetup.DRIVER_COMMAND,
        "available": True,
        "rerere_enabled": "true",
        "rerere_autoupdate": "true",
        "conflict_style": "zdiff3",
        "attributes_text": "\n".join(mergesetup.ATTRIBUTE_LINES) + "\n",
    }
    fields.update(overrides)
    return mergesetup.MergeSetup(**fields)


class MergeSetupRow(unittest.TestCase):
    def test_no_reading_carries_no_row(self):
        self.assertNotIn("merge-setup", names(doctor.run_checks(env())))

    def test_a_complete_setup_reads_ok(self):
        checks = doctor.run_checks(env(merge_setup=merge_setup()))
        rows = {check.name: check for check in checks}
        self.assertEqual(rows["merge-setup"].status, "ok")

    def test_a_missing_driver_warns_without_failing(self):
        checks = doctor.run_checks(env(merge_setup=merge_setup(driver_value=None)))
        rows = {check.name: check for check in checks}
        self.assertEqual(rows["merge-setup"].status, "warn")
        self.assertIn("make setup-hooks", rows["merge-setup"].fix)
        self.assertEqual(doctor.exit_code(checks), 0)


MAX_AGE_S = 14 * 86400


def open_temp_store(directory):
    from korapy import board as store

    return store.open_store(os.path.join(directory, "board.sqlite"))


def store_with(directory, *specs):
    """A temp store holding open rows: specs are (number, labels, priority, age_s[, extra])."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for spec in specs:
            number, labels, priority, age_s = spec[:4]
            extra = spec[4] if len(spec) > 4 else {}
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=number,
                    author="op",
                    state="open",
                    labels=list(labels),
                    priority=priority,
                    tracker_updated_at=NOW - age_s,
                    extra=dict(extra),
                ),
                operators=["op"],
                now=NOW,
            )
    finally:
        handle.close()


def held_env(directory, **overrides):
    fields = {
        "held_label": "hold",
        "held_max_age_s": MAX_AGE_S,
        "board_open_store": lambda: open_temp_store(directory),
    }
    fields.update(overrides)
    return env(**fields)


def held_row(checks):
    return next(check for check in checks if check.name == "held-tickets")


class HeldTickets(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        self.assertNotIn("held-tickets", names(doctor.run_checks(env())))

    def test_held_high_priority_and_long_held_tickets_warn(self):
        with tempfile.TemporaryDirectory(prefix="korapy-held-") as directory:
            store_with(
                directory,
                (7, ["hold", "priority:high"], "high", 100),
                (8, ["hold"], "low", 21 * 86400),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = held_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#7", row.detail)
        self.assertIn("app#8", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_quiet_store_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-held-") as directory:
            store_with(
                directory,
                (7, ["hold"], "low", 100),
                (8, [], "high", 100),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = held_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_board_rank_only_high_priority_warns(self):
        with tempfile.TemporaryDirectory(prefix="korapy-held-") as directory:
            store_with(directory, (9, ["hold"], "", 100, {"priority": "high"}))
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = held_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#9", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_truncation_tail_counts_the_rest(self):
        with tempfile.TemporaryDirectory(prefix="korapy-held-") as directory:
            store_with(
                directory,
                *[(number, ["hold", "priority:high"], "high", 100) for number in range(7, 13)],
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = held_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("6 held tickets need attention", row.detail)
        self.assertIn("and 1 more", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unreadable_store_fails(self):
        def broken():
            raise OSError("no store")

        checks = doctor.run_checks(held_env("unused", board_open_store=broken), now=NOW)
        row = held_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)


def dup_store_with(directory, *specs):
    """A temp store holding open rows: specs are (number, labels, title, body)."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for number, labels, title, body in specs:
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=number,
                    author="op",
                    state="open",
                    labels=list(labels),
                    priority="low",
                    title=title,
                    body=body,
                    tracker_updated_at=NOW,
                ),
                operators=["op"],
                now=NOW,
            )
    finally:
        handle.close()


def dup_row(checks):
    return next(check for check in checks if check.name == "backfill-duplicates")


class BackfillDuplicates(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        self.assertNotIn("backfill-duplicates", names(doctor.run_checks(env())))

    def test_quiet_store_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-dup-") as directory:
            dup_store_with(
                directory,
                (7, ["hold"], "Finding A", "body a"),
                (8, ["hold"], "Finding B", "body b"),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = dup_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_held_duplicate_group_warns(self):
        with tempfile.TemporaryDirectory(prefix="korapy-dup-") as directory:
            dup_store_with(
                directory,
                (7, ["hold"], "Same finding", "same body"),
                (8, [], "Same finding", "same body"),
                (9, ["hold"], "Other", "other body"),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = dup_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("1 duplicate group", row.detail)
        self.assertIn("app#7, app#8", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unheld_duplicates_read_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-dup-") as directory:
            dup_store_with(
                directory,
                (7, [], "Same finding", "same body"),
                (8, [], "Same finding", "same body"),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = dup_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unreadable_store_fails(self):
        def broken():
            raise OSError("no store")

        checks = doctor.run_checks(held_env("unused", board_open_store=broken), now=NOW)
        row = dup_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)


def conflict_store_with(directory, *specs):
    """A temp store holding open rows: specs are (number, labels, priority[, extra])."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for spec in specs:
            number, labels, priority = spec[0], spec[1], spec[2]
            extra = spec[3] if len(spec) > 3 else {}
            handle.upsert_item(
                store.Item(
                    repo="app",
                    number=number,
                    author="op",
                    state="open",
                    labels=list(labels),
                    priority=priority,
                    title=f"Finding {number}",
                    body=f"body {number}",
                    tracker_updated_at=NOW,
                    extra=dict(extra),
                ),
                operators=["op"],
                now=NOW,
            )
    finally:
        handle.close()


def conflict_row(checks):
    return next(check for check in checks if check.name == "priority-labels")


class PriorityLabels(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        self.assertNotIn("priority-labels", names(doctor.run_checks(env())))

    def test_conflicting_labels_warn_once_naming_the_ticket(self):
        with tempfile.TemporaryDirectory(prefix="korapy-conflict-") as directory:
            conflict_store_with(
                directory,
                (7, ["hold", "low"], ""),
                (8, ["hold", "priority:low", "low"], "low"),
                (9, ["hold", "priority:normal", "low"], "normal"),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = conflict_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#9", row.detail)
        self.assertIn("priority:normal", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_no_conflict_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-conflict-") as directory:
            conflict_store_with(
                directory,
                (7, ["hold", "low"], ""),
                (8, ["hold", "priority:low", "low"], "low"),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = conflict_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_board_rank_override_warns_with_the_resolved_class(self):
        with tempfile.TemporaryDirectory(prefix="korapy-conflict-") as directory:
            conflict_store_with(
                directory,
                (7, ["hold", "low"], "", {"priority": "high"}),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = conflict_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#7", row.detail)
        self.assertIn("resolves to 'high'", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_board_rank_beats_prefixed_label_in_the_detail(self):
        with tempfile.TemporaryDirectory(prefix="korapy-conflict-") as directory:
            conflict_store_with(
                directory,
                (9, ["hold", "priority:normal", "low"], "normal", {"priority": "high"}),
            )
            checks = doctor.run_checks(held_env(directory), now=NOW)
        row = conflict_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#9", row.detail)
        self.assertIn("board rank 'high'", row.detail)
        self.assertIn("resolves to 'high'", row.detail)
        self.assertNotIn("carries both 'priority:normal'", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unreadable_store_fails(self):
        def broken():
            raise OSError("no store")

        checks = doctor.run_checks(held_env("unused", board_open_store=broken), now=NOW)
        row = conflict_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)


def backfill_view(**overrides):
    view = {
        "enabled": True,
        "min_free_slots": 1,
        "max_per_pass": 3,
        "max_per_day": 20,
        "classes": ["low"],
        "require_green": True,
        "used": 0,
        "cap": 20,
        "day": "2026-12-03",
    }
    view.update(overrides)
    return view


def summary_event(released, held, skipped, free, top):
    return {
        "event": "backfill-summary",
        "at": NOW,
        "released": released,
        "held": held,
        "skipped": dict(skipped),
        "free": dict(free),
        "used": 0,
        "cap": 20,
        "top": top,
    }


def backfill_row(checks):
    return next(check for check in checks if check.name == "backfill")


class BackfillRow(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        self.assertNotIn("backfill", names(doctor.run_checks(env())))

    def test_unreadable_view_fails(self):
        checks = doctor.run_checks(env(backfill_view={"error": "no settings"}))
        row = backfill_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertIn("no settings", row.detail)
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_disabled_backfill_reads_ok(self):
        checks = doctor.run_checks(env(backfill_view=backfill_view(enabled=False)), now=NOW)
        row = backfill_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("disabled", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_enabled_backfill_without_a_pass_reads_ok(self):
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=[]), now=NOW)
        row = backfill_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("no pass has reported", row.detail)

    def test_recent_release_reads_ok_with_the_count(self):
        tail = [
            summary_event(2, 2, {}, {"acme": 6}, None),
            {"event": "pass_end", "at": NOW},
        ]
        checks = doctor.run_checks(
            env(backfill_view=backfill_view(used=2), journal_tail=tail), now=NOW
        )
        row = backfill_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("released 2", row.detail)
        self.assertIn("2/20", row.detail)

    def test_quiet_streak_with_slots_and_held_tickets_warns(self):
        tail = [
            summary_event(0, 12, {"no-free-slot": 12}, {"acme": 0}, "no-free-slot"),
            summary_event(0, 12, {"branch-not-green": 12}, {"acme": 3}, "branch-not-green"),
            summary_event(0, 10, {"branch-not-green": 10}, {"acme": 3}, "branch-not-green"),
        ]
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=tail), now=NOW)
        row = backfill_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("3 passes", row.detail)
        self.assertIn("branch-not-green", row.detail)
        self.assertIn("drive --plan", row.fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_short_streak_still_warns_while_tickets_wait(self):
        tail = [
            summary_event(0, 4, {"daily-bound": 4}, {"acme": 2}, "daily-bound"),
        ]
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=tail), now=NOW)
        row = backfill_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("1 pass", row.detail)
        self.assertIn("daily-bound", row.detail)

    def test_streak_broken_by_a_release_reads_ok(self):
        tail = [
            summary_event(1, 3, {"no-free-slot": 2}, {"acme": 0}, "no-free-slot"),
            summary_event(0, 2, {"no-free-slot": 2}, {"acme": 0}, "no-free-slot"),
            summary_event(0, 2, {"no-free-slot": 2}, {"acme": 0}, "no-free-slot"),
        ]
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=tail), now=NOW)
        self.assertEqual(backfill_row(checks).status, "ok")

    def test_zero_releases_without_free_slots_reads_ok(self):
        tail = [
            summary_event(0, 5, {"no-free-slot": 5}, {"acme": 0}, "no-free-slot"),
            summary_event(0, 5, {"no-free-slot": 5}, {"acme": 0}, "no-free-slot"),
            summary_event(0, 5, {"no-free-slot": 5}, {"acme": 0}, "no-free-slot"),
        ]
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=tail), now=NOW)
        row = backfill_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("no-free-slot", row.detail)

    def test_zero_releases_without_held_tickets_reads_ok(self):
        tail = [
            summary_event(0, 0, {}, {"acme": 3}, None),
            summary_event(0, 0, {}, {"acme": 3}, None),
            summary_event(0, 0, {}, {"acme": 3}, None),
        ]
        checks = doctor.run_checks(env(backfill_view=backfill_view(), journal_tail=tail), now=NOW)
        self.assertEqual(backfill_row(checks).status, "ok")


class LoadBackfillView(unittest.TestCase):
    def mapping(self, **overrides):
        values = {
            "drive.backfill.enabled": True,
            "drive.backfill.min_free_slots": 1,
            "drive.backfill.max_per_pass": 3,
            "drive.backfill.max_per_day": 20,
            "drive.backfill.classes": "low",
            "drive.backfill.require_green_default_branch": True,
        }
        values.update(overrides)
        return values

    def test_no_settings_means_no_row(self):
        self.assertIsNone(doctor.load_backfill_view(None))

    def test_view_carries_the_config_and_the_day_count(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-view-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            view = doctor.load_backfill_view(self.mapping(), day_path=path, today="2026-12-03")
        self.assertEqual(
            view,
            {
                "enabled": True,
                "min_free_slots": 1,
                "max_per_pass": 3,
                "max_per_day": 20,
                "classes": ["low"],
                "require_green": True,
                "used": 0,
                "cap": 20,
                "day": "2026-12-03",
            },
        )

    def test_disabled_config_still_loads(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-view-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            view = doctor.load_backfill_view(
                self.mapping(**{"drive.backfill.enabled": False}),
                day_path=path,
                today="2026-12-03",
            )
        self.assertFalse(view["enabled"])

    def test_bad_setting_loads_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-view-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            view = doctor.load_backfill_view(
                self.mapping(**{"drive.backfill.min_free_slots": 0}),
                day_path=path,
                today="2026-12-03",
            )
        self.assertIn("error", view)

    def test_view_resolves_through_the_one_resolver(self):
        from korapy import backfill

        with tempfile.TemporaryDirectory(prefix="korapy-backfill-view-") as tmp:
            path = os.path.join(tmp, "backfill-day.json")
            with mock.patch.object(
                doctor.backfill,
                "resolve_config",
                side_effect=backfill.BackfillError("boom"),
            ) as resolve:
                view = doctor.load_backfill_view(self.mapping(), day_path=path, today="2026-12-03")
        self.assertIn("error", view)
        resolve.assert_called_once_with(self.mapping())

    def write(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def isolated(self, config_dir):
        """Settings env reading only the temp host config, never outside."""
        env = {key: value for key, value in os.environ.items() if not key.startswith("KORAPY_")}
        env["KORAPY_CONFIG"] = config_dir
        return mock.patch.dict(os.environ, env, clear=True)

    def test_roots_report_the_ops_setting(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-roots-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            path = os.path.join(tmp, "backfill-day.json")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(os.path.join(ops, "korapy.toml"), "[drive.backfill]\nenabled = true\n")
            self.write(
                os.path.join(config_dir, "config.toml"), "[drive.backfill]\nenabled = false\n"
            )
            with self.isolated(config_dir):
                view = doctor.load_backfill_view(roots=[ops], day_path=path, today="2026-12-03")
        self.assertTrue(view["enabled"])

    def test_roots_that_disagree_are_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-split-") as tmp:
            roots = []
            for name, enabled in (("a", "true"), ("b", "false")):
                ops = os.path.join(tmp, name)
                os.makedirs(ops)
                self.write(
                    os.path.join(ops, "korapy.toml"), f"[drive.backfill]\nenabled = {enabled}\n"
                )
                roots.append(ops)
            config_dir = os.path.join(tmp, "config")
            path = os.path.join(tmp, "backfill-day.json")
            os.makedirs(config_dir)
            with self.isolated(config_dir):
                view = doctor.load_backfill_view(roots=roots, day_path=path, today="2026-12-03")
        self.assertIn("disagree", view["error"])

    def test_mislayered_repo_key_is_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-mis-") as tmp:
            ops = os.path.join(tmp, "ops")
            config_dir = os.path.join(tmp, "config")
            path = os.path.join(tmp, "backfill-day.json")
            os.makedirs(ops)
            os.makedirs(config_dir)
            self.write(
                os.path.join(ops, "korapy.toml"),
                '[[repo]]\nname = "app"\n\n[repo.drive.backfill]\nenabled = true\n',
            )
            with self.isolated(config_dir):
                view = doctor.load_backfill_view(roots=[ops], day_path=path, today="2026-12-03")
        self.assertIn("drive.backfill.enabled", view["error"])

    def test_no_roots_reads_the_host_layer(self):
        with tempfile.TemporaryDirectory(prefix="korapy-backfill-host-") as tmp:
            config_dir = os.path.join(tmp, "config")
            path = os.path.join(tmp, "backfill-day.json")
            os.makedirs(config_dir)
            self.write(
                os.path.join(config_dir, "config.toml"), "[drive.backfill]\nenabled = true\n"
            )
            with self.isolated(config_dir):
                view = doctor.load_backfill_view(roots=[], day_path=path, today="2026-12-03")
        self.assertTrue(view["enabled"])


def outbox_with(directory, *specs):
    """A temp store holding queued writes: specs are (number, age_s[, repo])."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for spec in specs:
            number, age_s = spec[:2]
            repo = spec[2] if len(spec) > 2 else "app"
            handle.upsert_item(
                store.Item(repo=repo, number=number, author="op", state="open"),
                operators=["op"],
                now=NOW - age_s,
            )
            handle.enqueue(repo, number, "agent", "agent-1", now=NOW - age_s)
    finally:
        handle.close()


def outbox_env(directory, **overrides):
    fields = {"board_open_store": lambda: open_temp_store(directory)}
    fields.update(overrides)
    return env(**fields)


def outbox_row(checks):
    return next(check for check in checks if check.name == "outbox")


class Outbox(unittest.TestCase):
    def test_no_reading_means_no_row(self):
        self.assertNotIn("outbox", names(doctor.run_checks(env())))

    def test_drained_store_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(directory)
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_fresh_queued_writes_stay_green(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(directory, (7, 60))
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_old_queued_writes_warn_naming_the_repos(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(
                directory,
                (7, 3601),
                (8, 3601, "other/repo"),
            )
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app", row.detail)
        self.assertIn("other/repo", row.detail)
        self.assertIn("1h ago", row.detail)
        self.assertIn("korapy sync --push", row.fix)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_many_fresh_queued_writes_warn(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(
                directory,
                *[(number, 60) for number in range(7, 17)],
            )
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("10 queued writes reach the 10-write warning mark", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_nine_fresh_writes_stay_green(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(
                directory,
                *[(number, 60) for number in range(7, 16)],
            )
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("9 queued writes", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_writes_at_age_boundary_stay_green(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(directory, (7, 3600), (8, 3600))
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "ok")
        self.assertIn("2 queued writes", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_single_old_write_warns_singular(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(directory, (7, 3601))
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("1 queued write (app)", row.detail)
        self.assertNotIn("writes", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_exactly_five_repos_name_all_with_no_tail(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(
                directory,
                *[(7 + index, 3601, f"repo-{index}") for index in range(5)],
            )
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("5 queued writes", row.detail)
        for index in range(5):
            self.assertIn(f"repo-{index}", row.detail)
        self.assertNotIn("more", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_many_repos_count_the_rest(self):
        with tempfile.TemporaryDirectory(prefix="korapy-outbox-") as directory:
            outbox_with(
                directory,
                *[(number, 3601, f"repo-{number}") for number in range(7, 13)],
            )
            checks = doctor.run_checks(outbox_env(directory), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("6 queued writes", row.detail)
        self.assertIn("and 1 more", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_unreadable_store_fails(self):
        def broken():
            raise OSError("no store")

        checks = doctor.run_checks(outbox_env("unused", board_open_store=broken), now=NOW)
        row = outbox_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)


def capacity(**overrides):
    values = {
        "slots": 3,
        "runs": 10,
        "max_wait_s": 2.0,
        "max_concurrent": 1,
        "load_per_cpu": 0.4,
        "max_load_factor": 1.2,
        "total_cap": 8,
        "live": 3,
    }
    values.update(overrides)
    return lane.Capacity(**values)


def lane_row(checks):
    rows = [check for check in checks if check.name == "test-lane"]
    assert len(rows) == 1
    return rows[0]


class LaneReadiness(unittest.TestCase):
    def test_no_row_without_a_reading(self):
        self.assertNotIn("test-lane", names(doctor.run_checks(env())))

    def test_a_quiet_host_reports_headroom(self):
        row = lane_row(doctor.run_checks(env(lane_readiness=capacity())))
        self.assertEqual(row.status, "ok")
        self.assertIn("higher agent count", row.detail)
        self.assertEqual(row.fix, "")
        self.assertEqual(doctor.exit_code(doctor.run_checks(env(lane_readiness=capacity()))), 0)

    def test_a_hot_host_warns(self):
        row = lane_row(doctor.run_checks(env(lane_readiness=capacity(load_per_cpu=2.5))))
        self.assertEqual(row.status, "warn")
        self.assertIn("2.5", row.detail)

    def test_a_saturated_lane_warns(self):
        row = lane_row(
            doctor.run_checks(env(lane_readiness=capacity(max_concurrent=3, max_wait_s=90.0)))
        )
        self.assertEqual(row.status, "warn")
        self.assertIn("lane", row.detail)

    def test_the_loader_builds_from_settings_and_journal(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = {"KORAPY_STATE": os.path.join(tmp.name, "state")}
        resolved = {
            "lanes.tests": 3,
            "lanes.wait_s": 1800.0,
            "admission.total_cap": 8,
            "admission.max_load_factor": 1.2,
        }
        lane.append_journal(
            {
                "schema_version": 1,
                "at": 1_700_000_000.0,
                "name": "tests",
                "waited_s": 2.0,
                "duration_s": 60.0,
                "exit": 0,
            },
            state,
        )
        reading = doctor.load_lane_readiness(
            resolved, ((live_entry(), registry.LIVE),), env=state, now=1_700_000_100.0
        )
        self.assertEqual((reading.slots, reading.runs, reading.live), (3, 1, 1))
        self.assertEqual(reading.max_load_factor, 1.2)

    def test_the_loader_reads_no_row_without_settings(self):
        self.assertIsNone(doctor.load_lane_readiness(None, ()))

    def test_the_loader_reads_no_row_for_a_broken_factor(self):
        resolved = {
            "lanes.tests": 3,
            "lanes.wait_s": 1800.0,
            "admission.total_cap": 8,
            "admission.max_load_factor": 0,
        }
        self.assertIsNone(doctor.load_lane_readiness(resolved, ()))


class LaneUnmarked(unittest.TestCase):
    def test_unmarked_units_warn_and_name_the_switch(self):
        checks = doctor.run_checks(env(lane_unmarked=("korapy-agent-lib-6", "korapy-agent-lib-5")))
        rows = [check for check in checks if check.name == "test-lane"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].status, "warn")
        self.assertIn("korapy-agent-lib-5", rows[0].detail)
        self.assertIn("korapy-agent-lib-6", rows[0].detail)
        self.assertIn("KORAPY_LANE=1", rows[0].detail)
        self.assertIn("KORAPY_LANE=1", rows[0].fix)

    def test_empty_unmarked_adds_no_row(self):
        self.assertNotIn("test-lane", names(doctor.run_checks(env(lane_unmarked=()))))

    def test_unmarked_and_readiness_report_two_rows(self):
        checks = doctor.run_checks(
            env(lane_readiness=capacity(), lane_unmarked=("korapy-agent-lib-5",))
        )
        rows = [check for check in checks if check.name == "test-lane"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].status, "warn")
        self.assertEqual(rows[1].status, "ok")

    def load(self, listed, stdout="", error=None, registry_error=None):
        project = SimpleNamespace(unit_prefix="korapy-agent-")

        def run(argv):
            if error is not None:
                raise error
            return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

        def list_fn(prefix):
            if isinstance(listed, Exception):
                raise listed
            return listed

        with mock.patch.object(doctor.projects, "load_all") as load_all:
            if registry_error is not None:
                load_all.side_effect = registry_error
            else:
                load_all.return_value = [project]
            return doctor.load_lane_unmarked(list_fn=list_fn, run=run)

    def show(self, *pairs):
        blocks = []
        for unit, env_text in pairs:
            block = f"Id={unit}.service"
            if env_text is not None:
                block += f"\nEnvironment={env_text}"
            blocks.append(block)
        return "\n\n".join(blocks) + "\n"

    def test_the_loader_names_units_missing_the_switch(self):
        listed = [("korapy-agent-lib-5", "active", "running")]
        stdout = self.show(
            ("korapy-agent-lib-5", "KORAPY_AGENT=1 KORAPY_PROJECT=a"),
        )
        self.assertEqual(self.load(listed, stdout), ("korapy-agent-lib-5",))

    def test_the_loader_is_quiet_when_every_unit_is_marked(self):
        listed = [("korapy-agent-lib-5", "active", "running")]
        stdout = self.show(("korapy-agent-lib-5", "KORAPY_LANE=1 KORAPY_AGENT=1"))
        self.assertEqual(self.load(listed, stdout), ())

    def test_the_loader_skips_dead_units_and_empty_hosts(self):
        self.assertEqual(self.load([("korapy-agent-lib-5", "inactive", "dead")], ""), ())
        self.assertEqual(self.load([], ""), ())

    def test_an_unreadable_registry_reads_no_reading(self):
        self.assertIsNone(self.load([], "", registry_error=doctor.projects.ProjectsError("gone")))

    def test_an_unreachable_listing_reads_no_units(self):
        self.assertEqual(self.load(units.Unreachable("no bus"), ""), ())

    def test_a_failing_show_reads_no_reading(self):
        listed = [("korapy-agent-lib-5", "active", "running")]
        self.assertIsNone(self.load(listed, "", error=units.Unreachable("no show")))


def hygiene_row(checks):
    rows = [check for check in doctor.run_checks(checks) if check.name == "hygiene"]
    assert len(rows) == 1, f"expected one hygiene row: {checks}"
    return rows[0]


class HygieneCheck(unittest.TestCase):
    def test_no_reading_carries_no_row(self):
        self.assertEqual(doctor.check_hygiene(None, None), [])
        self.assertNotIn("hygiene", names(doctor.run_checks(env())))

    def test_unusable_rules_are_a_failing_row(self):
        rows = doctor.check_hygiene("korapy.toml: [hygiene.x] bad selector", None)
        (row,) = rows
        self.assertEqual((row.name, row.status), ("hygiene", "fail"))
        self.assertIn("bad selector", row.detail)
        self.assertIn("korapy.toml", row.fix)

    def test_uncovered_artifacts_are_a_warning_naming_paths(self):
        rows = doctor.check_hygiene(None, ("/cache/acme/build-1102-slug",))
        (row,) = rows
        self.assertEqual((row.name, row.status), ("hygiene", "warn"))
        self.assertIn("build-1102-slug", row.detail)
        self.assertIn("hygiene", row.fix)

    def test_covered_artifacts_read_ok(self):
        (row,) = doctor.check_hygiene(None, ())
        self.assertEqual((row.name, row.status), ("hygiene", "ok"))

    def test_warning_row_in_a_report(self):
        row = hygiene_row(env(hygiene_uncovered=("/cache/acme/build-1102-slug",)))
        self.assertEqual(row.status, "warn")
        self.assertEqual(doctor.exit_code(doctor.run_checks(env())), 0)

    def test_failing_row_in_a_report(self):
        checks = doctor.run_checks(env(hygiene_error="korapy.toml: bad"))
        row = hygiene_row(env(hygiene_error="korapy.toml: bad"))
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)


class HygieneViewTest(unittest.TestCase):
    def test_settings_error_reads_as_no_reading(self):
        self.assertEqual(doctor.load_hygiene_view("boom"), (None, None, None))

    def test_missing_root_reads_as_no_reading(self):
        self.assertEqual(doctor.load_hygiene_view(None, root=None), (None, None, None))

    def test_broken_rules_are_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as ops:
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[hygiene.x]\nrepo = "acme"\nkind = "dir"\n')
            error, uncovered, shadowed = doctor.load_hygiene_view(None, root=ops)
            self.assertIsNotNone(error)
            self.assertIsNone(uncovered)
            self.assertIsNone(shadowed)

    def test_empty_base_reads_as_covered(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = os.path.join(tmp, "ops")
            os.makedirs(ops)
            with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
                handle.write('[[repo]]\nname = "acme"\nclone.path = "main"\n')
            cache = os.path.join(tmp, "cache")
            state = os.path.join(tmp, "state")
            os.makedirs(cache)
            os.makedirs(state)
            env_map = {"KORAPY_CACHE": cache, "KORAPY_STATE": state}
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None, root=ops, env=env_map, run=lambda args, cwd: proc()
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [])
            self.assertEqual(shadowed, [])

    def test_image_rule_is_planned_not_an_error(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(
                tmp,
                '[hygiene.acme-dev]\nrepo = "acme"\nkind = "image"\n'
                'prefix = "acme-dev"\nselector = "unreferenced"\nolder_than_days = 3\n'
                'tag_script = "bin/acme-tags"\n',
            )
            _cache, _state, env_map = self.base_env(tmp)
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None, root=ops, env=env_map, run=lambda args, cwd: proc()
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [])
            self.assertEqual(shadowed, [])

    def write_ops(self, tmp, text):
        ops = os.path.join(tmp, "ops")
        os.makedirs(ops, exist_ok=True)
        with open(os.path.join(ops, "korapy.toml"), "w", encoding="utf-8") as handle:
            handle.write(text)
        return ops

    def base_env(self, tmp):
        cache = os.path.join(tmp, "cache")
        state = os.path.join(tmp, "state")
        os.makedirs(cache, exist_ok=True)
        os.makedirs(state, exist_ok=True)
        return cache, state, {"KORAPY_CACHE": cache, "KORAPY_STATE": state}

    def test_failed_listing_reads_as_no_reading(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(tmp, '[[repo]]\nname = "acme"\nclone.path = "main"\n')
            _cache, _state, env_map = self.base_env(tmp)

            def down(args, cwd):
                raise OSError("git is gone")

            self.assertEqual(
                doctor.load_hygiene_view(None, root=ops, env=env_map, run=down),
                (None, None, None),
            )

    def test_nested_artifact_with_a_live_worktree_is_uncovered(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(tmp, '[[repo]]\nname = "acme"\nclone.path = "main"\n')
            cache, _state, env_map = self.base_env(tmp)
            nested = os.path.join(cache, "acme", "build-1102-slug")
            os.makedirs(nested)
            porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None,
                root=ops,
                env=env_map,
                run=lambda args, cwd: proc(porcelain),
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [nested])
            self.assertEqual(shadowed, [])

    def test_generic_main_token_does_not_hit_other_words(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(tmp, '[[repo]]\nname = "acme"\nclone.path = "main"\n')
            cache, _state, env_map = self.base_env(tmp)
            os.makedirs(os.path.join(cache, "domain"))
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None, root=ops, env=env_map, run=lambda args, cwd: proc()
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [])
            self.assertEqual(shadowed, [])

    def test_artifact_below_a_declared_root_is_covered(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(
                tmp,
                '[[repo]]\nname = "acme"\nclone.path = "main"\n'
                "[hygiene.acme-builds]\n"
                'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
                'path = "acme/builds"\nselector = "worktree"\n'
                'owner = "worktree"\ntemplate = "build-{worktree}"\n',
            )
            cache, _state, env_map = self.base_env(tmp)
            os.makedirs(os.path.join(cache, "acme", "builds", "build-1102-slug"))
            porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None,
                root=ops,
                env=env_map,
                run=lambda args, cwd: proc(porcelain),
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [])
            self.assertEqual(shadowed, [])

    def test_unshaped_token_dir_outside_roots_does_not_warn(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(
                tmp,
                '[[repo]]\nname = "acme"\nclone.path = "acme"\n'
                "[hygiene.acme-builds]\n"
                'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
                'path = "acme/builds"\nselector = "worktree"\n'
                'owner = "worktree"\ntemplate = "build-{worktree}"\n',
            )
            cache, _state, env_map = self.base_env(tmp)
            os.makedirs(os.path.join(cache, "acme"))
            porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None,
                root=ops,
                env=env_map,
                run=lambda args, cwd: proc(porcelain),
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [])
            self.assertEqual(shadowed, [])

    def test_shared_cache_under_a_ticket_root_is_shadowed(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(
                tmp,
                '[[repo]]\nname = "acme"\nclone.path = "main"\n'
                "[hygiene.acme-builds]\n"
                'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
                'path = "builds"\nselector = "worktree"\n'
                'owner = "worktree"\ntemplate = "build-{worktree}"\n',
            )
            cache, _state, env_map = self.base_env(tmp)
            shared = os.path.join(cache, "builds", "1102-slug-cache")
            os.makedirs(shared)
            stray = os.path.join(cache, "stray", "build-1102-slug")
            os.makedirs(stray)
            porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None,
                root=ops,
                env=env_map,
                run=lambda args, cwd: proc(porcelain),
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [stray])
            self.assertEqual(shadowed, [shared])

    def test_token_dir_warns_when_no_ticket_rule_exists(self):
        with tempfile.TemporaryDirectory(prefix="korapy-hygiene-") as tmp:
            ops = self.write_ops(
                tmp,
                '[[repo]]\nname = "acme"\nclone.path = "main"\n'
                "[hygiene.acme-scratch]\n"
                'repo = "acme"\nkind = "dir"\nbase = "cache"\n'
                'path = "acme/scratch"\nselector = "age"\ndays = 7\n',
            )
            cache, _state, env_map = self.base_env(tmp)
            nested = os.path.join(cache, "acme", "build-1102-slug")
            os.makedirs(nested)
            porcelain = "worktree /wt/acme/.worktrees/1102-slug\nbranch refs/heads/feat/1102-slug\n"
            error, uncovered, shadowed = doctor.load_hygiene_view(
                None,
                root=ops,
                env=env_map,
                run=lambda args, cwd: proc(porcelain),
            )
            self.assertIsNone(error)
            self.assertEqual(uncovered, [nested])
            self.assertEqual(shadowed, [])


class HygieneShadowedCheck(unittest.TestCase):
    def test_ok_row_names_shadowed_entries_separately(self):
        (row,) = doctor.check_hygiene(None, [], ("/cache/builds/1102-slug-cache",))
        self.assertEqual((row.name, row.status), ("hygiene", "ok"))
        self.assertIn("cover", row.detail)
        self.assertIn("1102-slug-cache", row.detail)
        self.assertIn("never candidates", row.detail)

    def test_warn_row_names_shadowed_entries_separately(self):
        (row,) = doctor.check_hygiene(
            None, ("/cache/stray/build-1102-slug",), ("/cache/builds/1102-slug-cache",)
        )
        self.assertEqual((row.name, row.status), ("hygiene", "warn"))
        self.assertIn("build-1102-slug", row.detail)
        self.assertIn("1102-slug-cache", row.detail)

    def test_ok_row_without_shadowed_is_unchanged(self):
        (row,) = doctor.check_hygiene(None, [], ())
        self.assertEqual(
            (row.name, row.status, row.detail),
            ("hygiene", "ok", "hygiene rules cover the per-ticket artifacts"),
        )


def stalled_store_with(directory, *specs):
    """A temp store holding claimed rows: specs are (number, agent, age_s[, repo])."""
    from korapy import board as store

    handle = open_temp_store(directory)
    try:
        for spec in specs:
            number, agent, age_s = spec[:3]
            repo = spec[3] if len(spec) > 3 else "app"
            handle.upsert_item(
                store.Item(
                    repo=repo,
                    number=number,
                    author="op",
                    state="open",
                    labels=[],
                    priority="low",
                    title=f"Title {number}",
                    body="Body",
                    tracker_updated_at=NOW,
                ),
                operators=["op"],
                now=NOW,
            )
            handle.claim(repo, number, agent, "host-1", now=NOW - age_s)
    finally:
        handle.close()


def stalled_env(directory, **overrides):
    fields = {"board_open_store": lambda: open_temp_store(directory)}
    fields.update(overrides)
    return env(**fields)


def stalled_row(checks):
    return next(check for check in checks if check.name == "worker-stalled")


def stalled_entry(outcome, *, role="worker", state="finished", repo="app", number=7, project=""):
    return (
        {
            "id": f"unit-{number}",
            "role": role,
            "outcome": outcome,
            "ended_at": NOW - 7200.0,
            "ticket": {"project": project, "repo": repo, "number": number},
        },
        state,
    )


class WorkerStalled(unittest.TestCase):
    def test_managed_prefix_mirrors_the_loop(self):
        from korapy import drive

        self.assertEqual(doctor.MANAGED_AGENT_PREFIX, drive.MANAGED_PREFIX)

    def test_no_reading_means_no_row(self):
        self.assertNotIn("worker-stalled", names(doctor.run_checks(env())))

    def test_an_unclaimed_store_reads_ok(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            store_with(directory, (7, [], "low", 100))
            checks = doctor.run_checks(stalled_env(directory), now=NOW)
        row = stalled_row(checks)
        self.assertEqual(row.status, "ok")

    def test_a_failed_worker_with_no_live_entry_warns_with_its_terminal_state(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 7200))
            checks = doctor.run_checks(
                stalled_env(
                    directory,
                    registry_rows=[stalled_entry("failed")],
                    worker_stalled_max_age_s=1800,
                ),
                now=NOW,
            )
        row = stalled_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#7", row.detail)
        self.assertIn("last run failed", row.detail)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_a_live_entry_clears_the_warning(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 7200))
            live = (
                {
                    "id": "unit-7",
                    "role": "worker",
                    "ticket": {"project": "", "repo": "app", "number": 7},
                },
                registry.LIVE,
            )
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[live, stalled_entry("failed")]), now=NOW
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_a_young_claim_stays_quiet(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 100))
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[stalled_entry("failed")]), now=NOW
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_a_reviewer_holder_never_lands_here(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 7200))
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[stalled_entry("ok", role="reviewer")]),
                now=NOW,
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_a_foreign_holder_never_lands_here(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "manual-9", 7200))
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[stalled_entry("failed")]), now=NOW
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_a_ticket_with_no_entry_names_it(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            checks = doctor.run_checks(stalled_env(directory, registry_rows=[]), now=NOW)
        row = stalled_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("no registry entry", row.detail)

    def test_a_run_without_an_outcome_names_it(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            entry, state = stalled_entry("failed")
            entry = dict(entry, outcome=None)
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[(entry, state)]), now=NOW
            )
        row = stalled_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("no finished run", row.detail)

    def test_a_broken_store_fails_the_row(self):
        def broken():
            raise OSError("no store")

        checks = doctor.run_checks(stalled_env("unused", board_open_store=broken), now=NOW)
        row = stalled_row(checks)
        self.assertEqual(row.status, "fail")
        self.assertEqual(doctor.exit_code(checks), 1)

    def test_a_short_spelling_joins_through_the_repo_maps(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400, "owner/app"))
            rows = [stalled_entry("failed", repo="app", project="blue")]
            maps = {"blue": {"app": "owner/app"}}
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=rows, repo_maps=maps), now=NOW
            )
        row = stalled_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("owner/app#7", row.detail)
        self.assertIn("last run failed", row.detail)

    def test_a_mapped_live_entry_clears_the_warning(self):
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 7200, "owner/app"))
            live = stalled_entry("failed", repo="app", project="blue", state=registry.LIVE)
            maps = {"blue": {"app": "owner/app"}}
            checks = doctor.run_checks(
                stalled_env(directory, registry_rows=[live], repo_maps=maps), now=NOW
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_the_row_shares_the_claimed_window(self):
        from korapy import boardsweep

        self.assertEqual(boardsweep.DEFAULT_CLAIMED_MAX_AGE_S, 86400)
        self.assertEqual(env().worker_stalled_max_age_s, boardsweep.DEFAULT_CLAIMED_MAX_AGE_S)
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            checks = doctor.run_checks(stalled_env(directory, registry_rows=[]), now=NOW)
        row = stalled_row(checks)
        self.assertEqual(row.status, "warn")
        self.assertIn("app#7", row.detail)

    def test_a_card_with_an_open_pull_is_not_stalled(self):
        from korapy import boardsweep

        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            checks = doctor.run_checks(
                stalled_env(
                    directory,
                    registry_rows=[],
                    worker_stalled_max_age_s=boardsweep.DEFAULT_CLAIMED_MAX_AGE_S,
                    worker_stalled_pulls=frozenset({("app", 7)}),
                ),
                now=NOW,
            )
        self.assertEqual(stalled_row(checks).status, "ok")

    def test_unknown_pulls_lists_the_card(self):
        from korapy import boardsweep

        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            checks = doctor.run_checks(
                stalled_env(
                    directory,
                    registry_rows=[],
                    worker_stalled_max_age_s=boardsweep.DEFAULT_CLAIMED_MAX_AGE_S,
                    worker_stalled_pulls=None,
                ),
                now=NOW,
            )
        self.assertEqual(stalled_row(checks).status, "warn")


class WorkerStalledPulls(unittest.TestCase):
    """The `worker-stalled` pulls listing: ticket keys with an open pull."""

    def fake_tracker(self, by_issue=None, complete=True, error=None):
        from korapy import tracker as iface

        class FakeTracker:
            def __init__(self):
                self.calls = []

            def pulls_index(self, repo, max_calls, **_over):
                self.calls.append((repo, max_calls))
                if error is not None:
                    raise error
                return iface.PullsIndex(dict(by_issue or {}), 1, complete)

        tracker = FakeTracker()
        return tracker, lambda repo: tracker

    def test_an_open_pull_files_its_ticket(self):
        from types import SimpleNamespace

        from korapy import sync

        pull = SimpleNamespace(kind="pr", state="open")
        tracker, factory = self.fake_tracker(by_issue={7: [pull]})
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
                pulls_max_calls=sync.DEFAULT_PULLS_MAX_CALLS,
            )
        self.assertEqual(found, frozenset({("app", 7)}))
        self.assertEqual(tracker.calls, [("app", sync.DEFAULT_PULLS_MAX_CALLS)])

    def test_a_closed_pull_files_nothing(self):
        from types import SimpleNamespace

        pull = SimpleNamespace(kind="pr", state="closed")
        _, factory = self.fake_tracker(by_issue={7: [pull]})
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertEqual(found, frozenset())

    def test_a_young_claim_costs_no_listing(self):
        _, factory = self.fake_tracker(by_issue={7: []})
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 100))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertEqual(found, frozenset())

    def test_a_listing_failure_reads_as_unknown(self):
        _, factory = self.fake_tracker(error=OSError("tracker down"))
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertIsNone(found)

    def test_a_partial_listing_reads_as_unknown(self):
        from types import SimpleNamespace

        pull = SimpleNamespace(kind="pr", state="open")
        _, factory = self.fake_tracker(by_issue={7: [pull]}, complete=False)
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertIsNone(found)

    def test_an_unknown_tracker_repo_holds_no_pulls(self):
        def factory(repo):
            raise KeyError(repo)

        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "drive-aaa-7", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertEqual(found, frozenset())

    def test_missing_seams_read_as_unknown(self):
        self.assertIsNone(doctor.load_worker_stalled_pulls(None, None, max_age_s=86400, now=NOW))

    def test_a_foreign_claim_costs_no_listing(self):
        tracker, factory = self.fake_tracker(by_issue={7: []})
        with tempfile.TemporaryDirectory(prefix="korapy-stalled-") as directory:
            stalled_store_with(directory, (7, "manual-9", 3 * 86400))
            found = doctor.load_worker_stalled_pulls(
                lambda: open_temp_store(directory),
                factory,
                max_age_s=86400,
                now=NOW,
            )
        self.assertEqual(found, frozenset())
        self.assertEqual(tracker.calls, [])

    def test_the_listing_budget_mirrors_the_drive_default(self):
        from korapy import drive, sync

        self.assertEqual(sync.DEFAULT_PULLS_MAX_CALLS, drive.DEFAULT_PULLS_MAX_CALLS)


class ServeSnapshotRowTest(unittest.TestCase):
    """The `serve-snapshot` row: build time, served age, slow warning."""

    def test_no_reading_carries_no_row(self):
        self.assertEqual(doctor.check_serve_snapshot(None), [])

    def test_healthy_build_is_ok_with_build_and_age(self):
        view = doctor.ServeSnapshot(build_s=0.4, age_s=3.0, error=None)
        (row,) = doctor.check_serve_snapshot(view)
        self.assertEqual(row.name, "serve-snapshot")
        self.assertEqual(row.status, "ok")
        self.assertIn("0.4", row.detail)
        self.assertIn("3", row.detail)

    def test_slow_build_warns_above_two_seconds(self):
        view = doctor.ServeSnapshot(build_s=6.0, age_s=6.0, error=None)
        (row,) = doctor.check_serve_snapshot(view)
        self.assertEqual(row.status, "warn")
        self.assertIn("6.0", row.detail)
        self.assertTrue(row.fix)

    def test_serving_stale_after_a_failed_build_warns(self):
        view = doctor.ServeSnapshot(build_s=0.4, age_s=30.0, error="disk gone")
        (row,) = doctor.check_serve_snapshot(view)
        self.assertEqual(row.status, "warn")
        self.assertIn("disk gone", row.detail)

    def test_unreadable_view_fails(self):
        (row,) = doctor.check_serve_snapshot(ValueError("boom"))
        self.assertEqual(row.name, "serve-snapshot")
        self.assertEqual(row.status, "fail")

    def test_non_numeric_build_reads_unknown_instead_of_a_traceback(self):
        raw: dict = {"build_s": "slow", "age_s": "old", "error": None}
        view = doctor.ServeSnapshot(**raw)
        (row,) = doctor.check_serve_snapshot(view)
        self.assertEqual(row.name, "serve-snapshot")
        self.assertEqual(row.status, "ok")
        self.assertIn("unknown", row.detail)

    def test_loader_coerces_string_numbers_and_drops_garbage(self):
        def fetch(addr, timeout):
            return {"snapshot_age_s": "nope", "snapshot_build_s": "0.5", "snapshot_error": None}

        view = doctor.load_serve_snapshot_view(
            {"serve.bind": "127.0.0.1", "serve.port": 8420}, fetch=fetch
        )
        self.assertEqual(view, doctor.ServeSnapshot(build_s=0.5, age_s=None, error=None))

    def test_loader_probes_the_local_health_route(self):
        seen = []

        def fetch(addr, timeout):
            seen.append((addr, timeout))
            return {"snapshot_age_s": 1.0, "snapshot_build_s": 0.5, "snapshot_error": None}

        view = doctor.load_serve_snapshot_view(
            {"serve.bind": "127.0.0.1", "serve.port": 8420}, fetch=fetch
        )
        self.assertEqual(view, doctor.ServeSnapshot(build_s=0.5, age_s=1.0, error=None))
        self.assertEqual(seen, [(("127.0.0.1", 8420), mock.ANY)])

    def test_loader_refused_server_reads_no_row(self):
        def fetch(addr, timeout):
            raise ConnectionRefusedError("down")

        self.assertIsNone(
            doctor.load_serve_snapshot_view(
                {"serve.bind": "127.0.0.1", "serve.port": 8420}, fetch=fetch
            )
        )


class GithubChargesRow(unittest.TestCase):
    def budget(self, rest, graphql):
        def bucket(remaining, limit):
            return {"remaining": remaining, "limit": limit, "resets_at": 2000.0}

        return {
            "read_at": 1000.0,
            "buckets": {"rest": bucket(*rest), "graphql": bucket(*graphql)},
        }

    def test_no_readings_carry_no_row(self):
        self.assertNotIn("github-charges", names(doctor.run_checks(env())))

    def test_charged_and_measured_read_ok(self):
        checks = doctor.run_checks(
            env(
                pacer_charged_view={"core": 40.0, "graphql": 12.0},
                github_budget_view=self.budget((4870, 5000), (4959, 5000)),
            )
        )
        rows = {check.name: check for check in checks}
        row = rows["github-charges"]
        self.assertEqual(row.status, "ok")
        self.assertIn("charged", row.detail)
        self.assertIn("measured", row.detail)
        self.assertIn("40", row.detail)
        self.assertIn("130", row.detail)

    def test_unknown_halves_read_as_unknown(self):
        checks = doctor.run_checks(
            env(
                pacer_charged_view={"core": None, "graphql": 12.0},
                github_budget_view=self.budget((None, 5000), (4959, 5000)),
            )
        )
        rows = {check.name: check for check in checks}
        self.assertIn("unknown", rows["github-charges"].detail)

    def test_a_charged_reading_without_a_budget_still_rows(self):
        checks = doctor.run_checks(env(pacer_charged_view={"core": 40.0, "graphql": 12.0}))
        rows = {check.name: check for check in checks}
        self.assertEqual(rows["github-charges"].status, "ok")
        self.assertIn("unknown", rows["github-charges"].detail)


if __name__ == "__main__":
    unittest.main()
