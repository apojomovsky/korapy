"""`make tui` builds now for a person and queues only on the lane switch.

A person who runs `make tui` wants the tool built, with no queue and no
timeout, while a run with `LANE=1` (or `KORAPY_LANE=1` in the
environment) takes a lane slot like every other suite. The launch
overlay exports the switch for every agent run, the Makefile queues
only when it is set, and the build itself compiles natively with
cargo when it is on PATH (DOCKER=1 or no cargo falls back to the
Docker build). No test here calls a real cargo, a real docker, the
network or the real state dirs: `cargo` and `docker` are fakes on
a temp PATH, the runner is an injected seam, and the file copies land in a
temp tree.
"""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from korapy import tuibuild

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = ROOT / "Makefile"
CONFIG_DOC = ROOT / "docs" / "configuration.md"
DESIGN_DOC = ROOT / "docs" / "20-tui-dashboard.md"
GUIDE_DOC = ROOT / "docs" / "guide.md"
TUI_README = ROOT / "tui" / "README.md"

VERSION_LINE = "korapy-tui 0.1.0 (api 1 schema 12)"

#: The contexts the Makefile passes to the module (its TUI_BUILD_CONTEXTS).
CONTEXT_ARGV = [
    "--build-context",
    "fixture=docs/assets",
    "--build-context",
    "words=src/korapy/web/next",
]

#: The one sentence docs/20 and tui/README.md say about the new build.
PERSON_SENTENCE = (
    "A person's `make tui` builds natively with cargo when it is on PATH "
    "(DOCKER=1 forces the Docker build), with no lane queue unless "
    "`LANE=1` opts in."
)

#: The one sentence docs/configuration.md states the lane rule with.
LANE_SENTENCE = (
    "a command queues on the lane only when the lane switch is set "
    "(`LANE=1`, or `KORAPY_LANE=1` in the environment)."
)


class Script:
    """Canned processes keyed by argv predicates; records every call."""

    def __init__(self):
        self.calls = []
        self._rules = []

    def when(self, match, respond):
        """Answer commands matching `match(argv)` with `respond(argv, cwd)`."""
        self._rules.append((match, respond))
        return self

    def __call__(self, argv, cwd, capture):
        argv = list(argv)
        self.calls.append((argv, cwd, capture))
        for match, respond in self._rules:
            if match(argv):
                return respond(argv, cwd)
        raise AssertionError("unexpected command: %r" % (argv,))

    def argv_list(self):
        """Every recorded argv, in order."""
        return [argv for argv, _, _ in self.calls]

    def names(self):
        """The program of every recorded command, in order."""
        return [argv[0] for argv in self.argv_list()]


def start(*prefix):
    """Match commands starting with `prefix`."""

    def match(argv):
        return argv[: len(prefix)] == list(prefix)

    return match


def proc(exit=0, out=""):
    """A canned result with no side effects."""
    return lambda argv, cwd: tuibuild.Proc(exit, out)


def make_root(files=()):
    """A temp repo root holding a tui checkout with `files` created in it."""
    tmp = tempfile.TemporaryDirectory(prefix="korapy-tuibuild-")
    root = Path(tmp.name)
    (root / "tui" / "src").mkdir(parents=True)
    (root / "tui" / "Cargo.toml").write_text('[package]\nname = "korapy-tui"\n', encoding="utf-8")
    for name, content in files:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
    return tmp, root


class PlanTest(unittest.TestCase):
    """cargo on PATH picks native; DOCKER=1 or no cargo picks Docker."""

    def which(self, present):
        return lambda name: "/fake/bin/%s" % name if name in present else None

    def test_cargo_present_picks_native(self):
        self.assertEqual(tuibuild.plan({}, self.which({"cargo"})), "native")

    def test_docker_forces_docker_with_cargo_present(self):
        self.assertEqual(tuibuild.plan({"DOCKER": "1"}, self.which({"cargo"})), "docker")

    def test_docker_zero_builds_natively(self):
        self.assertEqual(tuibuild.plan({"DOCKER": "0"}, self.which({"cargo"})), "native")

    def test_an_empty_docker_builds_natively(self):
        self.assertEqual(tuibuild.plan({"DOCKER": ""}, self.which({"cargo"})), "native")

    def test_cargo_absent_falls_back_to_docker(self):
        self.assertEqual(tuibuild.plan({}, self.which(set())), "docker")

    def test_cargo_absent_with_docker_flag_stays_docker(self):
        self.assertEqual(tuibuild.plan({"DOCKER": "1"}, self.which(set())), "docker")


class FetchTest(unittest.TestCase):
    """The offline probe decides: missing crates fetch once, other errors do not."""

    def test_missing_crates_need_one_fetch(self):
        for out in (
            "error: failed to download `serde v1` (offline)",
            "error: no matching package named `ratatui` found",
            "warning: not in the cache, cannot build offline",
        ):
            with self.subTest(out=out):
                self.assertTrue(tuibuild.needs_fetch(out))

    def test_other_errors_never_fetch(self):
        for out in (
            "",
            "error: expected manifest, found virtual manifest",
            "error[E0308]: mismatched types",
        ):
            with self.subTest(out=out):
                self.assertFalse(tuibuild.needs_fetch(out))


class NativeBuildTest(unittest.TestCase):
    """The native path streams cargo, copies atomically and prints the pair."""

    def run_main(self, root, script, env, monotonic=None):
        out, err = io.StringIO(), io.StringIO()
        ticks = iter([100.0, 142.5])
        with redirect_stdout(out), redirect_stderr(err):
            code = tuibuild.main(
                [],
                env=env,
                root=str(root),
                run=script,
                which=lambda name: "/fake/cargo" if name == "cargo" else None,
                monotonic=monotonic or (lambda: next(ticks)),
            )
        return code, out.getvalue(), err.getvalue()

    def cargo_script(self, root, probe_out="", build_exit=0):
        """Fake cargo: probe answers `probe_out`, build writes the binary."""
        script = Script()

        def build(argv, cwd):
            if build_exit != 0:
                return tuibuild.Proc(build_exit, "error: fake build failure")
            target = Path(cwd) / "target" / "release"
            target.mkdir(parents=True, exist_ok=True)
            (target / "korapy-tui").write_text("#!/bin/sh\necho %s\n" % VERSION_LINE)
            return tuibuild.Proc(0, "")

        script.when(start("cargo", "metadata"), proc(0 if not probe_out else 1, probe_out))
        script.when(start("cargo", "fetch"), proc(0, ""))
        script.when(start("cargo", "build"), build)
        script.when(start("tui"), lambda argv, cwd: tuibuild.Proc(0, ""))
        binary = root / "tui" / "target" / "korapy-tui"
        script.when(
            lambda argv: argv[:1] == [str(binary)],
            proc(0, VERSION_LINE + "\n"),
        )
        return script

    def test_native_build_streams_offline_locked_and_installs_atomically(self):
        tmp, root = make_root([("tui/Cargo.lock", "version = 3\n")])
        self.addCleanup(tmp.cleanup)
        script = self.cargo_script(root)
        code, out, err = self.run_main(root, script, {})
        self.assertEqual((code, err), (0, ""))
        build = [argv for argv in script.argv_list() if argv[:2] == ["cargo", "build"]]
        self.assertEqual(len(build), 1)
        self.assertEqual(build[0], ["cargo", "build", "--locked", "--offline", "--release"])
        self.assertNotIn("docker", script.names())
        self.assertNotIn("lane", " ".join(" ".join(a) for a in script.argv_list()))
        binary = root / "tui" / "target" / "korapy-tui"
        self.assertTrue(binary.is_file())
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())
        self.assertIn(VERSION_LINE, out)
        self.assertIn("42.5s", out)

    def test_incomplete_cache_fetches_once_over_the_network(self):
        tmp, root = make_root([("tui/Cargo.lock", "version = 3\n")])
        self.addCleanup(tmp.cleanup)
        script = self.cargo_script(root, probe_out="error: failed to download x (offline)")
        code, out, err = self.run_main(root, script, {})
        self.assertEqual((code, err), (0, ""))
        fetch = [argv for argv in script.argv_list() if argv[:2] == ["cargo", "fetch"]]
        self.assertEqual(fetch, [["cargo", "fetch"]])
        self.assertIn("network", out)

    def test_no_lock_file_fetches_once_then_builds_unlocked(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.cargo_script(root)
        code, out, err = self.run_main(root, script, {})
        self.assertEqual((code, err), (0, ""))
        fetch = [argv for argv in script.argv_list() if argv[:2] == ["cargo", "fetch"]]
        self.assertEqual(fetch, [["cargo", "fetch"]])
        build = [argv for argv in script.argv_list() if argv[:2] == ["cargo", "build"]]
        self.assertEqual(build, [["cargo", "build", "--offline", "--release"]])
        self.assertIn("network", out)

    def test_failed_build_leaves_the_old_binary_untouched(self):
        tmp, root = make_root(
            [
                ("tui/Cargo.lock", "version = 3\n"),
                ("tui/target/korapy-tui", b"old-binary"),
            ]
        )
        self.addCleanup(tmp.cleanup)
        script = self.cargo_script(root, build_exit=101)
        code, out, err = self.run_main(root, script, {})
        self.assertEqual(code, 101)
        binary = root / "tui" / "target" / "korapy-tui"
        self.assertEqual(binary.read_bytes(), b"old-binary")
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())

    def test_failed_fetch_leaves_the_old_binary_untouched(self):
        tmp, root = make_root(
            [
                ("tui/target/korapy-tui", b"old-binary"),
            ]
        )
        self.addCleanup(tmp.cleanup)
        script = Script()
        script.when(start("cargo", "fetch"), proc(1, "network unreachable"))
        code, out, err = self.run_main(root, script, {})
        self.assertEqual(code, 1)
        self.assertEqual((root / "tui" / "target" / "korapy-tui").read_bytes(), b"old-binary")

    def test_failed_rename_leaves_the_old_binary_untouched_and_fails(self):
        """A failed rename reports failure instead of a stale success."""
        tmp, root = make_root(
            [
                ("tui/Cargo.lock", "version = 3\n"),
                ("tui/target/korapy-tui", b"old-binary"),
            ]
        )
        self.addCleanup(tmp.cleanup)
        script = self.cargo_script(root)
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            code, out, err = self.run_main(root, script, {})
        self.assertEqual(code, 1)
        self.assertIn("cannot install", err)
        self.assertEqual((root / "tui" / "target" / "korapy-tui").read_bytes(), b"old-binary")
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())


class DockerBuildTest(unittest.TestCase):
    """The Docker fallback keeps the prune, the extract and the pair."""

    def run_main(self, root, script, env, argv=None):
        out, err = io.StringIO(), io.StringIO()
        ticks = iter([10.0, 94.0])
        with redirect_stdout(out), redirect_stderr(err):
            code = tuibuild.main(
                list(CONTEXT_ARGV) if argv is None else argv,
                env=env,
                root=str(root),
                run=script,
                which=lambda name: None,
                monotonic=lambda: next(ticks),
            )
        return code, out.getvalue(), err.getvalue()

    def docker_script(self, root, ids=("sha256:prev", "sha256:new"), rm_exit=0, cp_exit=0):
        """Fake docker: inspect answers `ids` in order, cp writes the tmp."""
        script = Script()
        id_list = list(ids)

        def inspect(argv, cwd):
            if id_list:
                return tuibuild.Proc(0, id_list.pop(0) + "\n")
            return tuibuild.Proc(1, "")

        def create(argv, cwd):
            return tuibuild.Proc(0, "cid123\n")

        def cp(argv, cwd):
            if cp_exit != 0:
                return tuibuild.Proc(cp_exit, "no such container")
            Path(argv[-1]).write_text("new-binary")
            return tuibuild.Proc(0, "")

        script.when(start("docker", "image", "inspect"), inspect)
        script.when(start("docker", "buildx", "build"), proc(0, ""))
        script.when(start("docker", "create"), create)
        script.when(start("docker", "cp"), cp)
        script.when(start("docker", "image", "rm"), proc(rm_exit, ""))
        script.when(start("docker", "rm"), proc(0, ""))
        binary = root / "tui" / "target" / "korapy-tui"
        script.when(
            lambda argv: argv[:1] == [str(binary)],
            proc(0, VERSION_LINE + "\n"),
        )
        return script

    def test_docker_build_splices_argv_contexts_verbatim_and_extracts(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root)
        code, out, err = self.run_main(root, script, {"DOCKER": "1"})
        self.assertEqual((code, err), (0, ""))
        builds = [argv for argv in script.argv_list() if argv[:2] == ["docker", "buildx"]]
        self.assertEqual(len(builds), 1)
        self.assertIn("--target", builds[0])
        self.assertIn("build", builds[0])
        self.assertIn("-t", builds[0])
        self.assertIn("korapy-tui:local", builds[0])
        load_at = builds[0].index("--load")
        target_at = builds[0].index("--target")
        self.assertEqual(builds[0][load_at + 1 : target_at], CONTEXT_ARGV)
        self.assertNotIn("cargo", script.names())
        binary = root / "tui" / "target" / "korapy-tui"
        self.assertEqual(binary.read_text(), "new-binary")
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())
        self.assertIn(VERSION_LINE, out)
        self.assertIn("84.0s", out)

    def test_stray_argv_is_a_usage_error(self):
        for argv in (["--bogus"], ["--build-context"], ["--build-context", ""]):
            with self.subTest(argv=argv):
                tmp, root = make_root()
                self.addCleanup(tmp.cleanup)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = tuibuild.main(
                        argv,
                        env={"DOCKER": "1"},
                        root=str(root),
                        run=Script(),
                        which=lambda name: None,
                    )
                self.assertEqual(code, 4)
                self.assertIn("usage", err.getvalue())

    def test_cargo_absent_falls_back_to_docker_without_the_flag(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root)
        code, out, err = self.run_main(root, script, {})
        self.assertEqual((code, err), (0, ""))
        self.assertIn("docker", script.names())
        self.assertIn("cargo is not on PATH", out)

    def test_prune_removes_the_prior_id_only_after_a_changed_retag(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root)
        code, _, _ = self.run_main(root, script, {})
        self.assertEqual(code, 0)
        rms = [argv for argv in script.argv_list() if argv[:3] == ["docker", "image", "rm"]]
        self.assertEqual(rms, [["docker", "image", "rm", "sha256:prev"]])

    def test_prune_skips_an_unchanged_id(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root, ids=("sha256:same", "sha256:same"))
        code, _, _ = self.run_main(root, script, {})
        self.assertEqual(code, 0)
        rms = [argv for argv in script.argv_list() if argv[:3] == ["docker", "image", "rm"]]
        self.assertEqual(rms, [])

    def test_prune_skips_a_first_build_with_no_prior_id(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root, ids=())
        code, _, _ = self.run_main(root, script, {})
        self.assertEqual(code, 0)
        rms = [argv for argv in script.argv_list() if argv[:3] == ["docker", "image", "rm"]]
        self.assertEqual(rms, [])

    def test_refused_prune_prints_a_note_and_keeps_the_build_green(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root, rm_exit=1)
        out, err = io.StringIO(), io.StringIO()
        ticks = iter([10.0, 94.0])
        with redirect_stdout(out), redirect_stderr(err):
            code = tuibuild.main(
                [],
                env={},
                root=str(root),
                run=script,
                which=lambda name: None,
                monotonic=lambda: next(ticks),
            )
        self.assertEqual((code, err.getvalue()), (0, ""))
        self.assertIn("leaving previous image sha256:prev in place", out.getvalue())

    def test_never_forces_or_prunes(self):
        tmp, root = make_root()
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root)
        code, _, _ = self.run_main(root, script, {})
        self.assertEqual(code, 0)
        for argv in script.argv_list():
            self.assertNotIn("--force", argv)
            self.assertNotIn("prune", argv)
            self.assertNotIn("rmi", argv)
            for index, item in enumerate(argv):
                if item == "-f":
                    self.assertEqual(argv[index + 1], "tui/Dockerfile")

    def test_failed_extract_leaves_the_old_binary_untouched(self):
        tmp, root = make_root([("tui/target/korapy-tui", b"old-binary")])
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root, cp_exit=1)
        code, _, _ = self.run_main(root, script, {})
        self.assertEqual(code, 1)
        self.assertEqual((root / "tui" / "target" / "korapy-tui").read_bytes(), b"old-binary")
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())

    def test_failed_rename_leaves_the_old_binary_untouched_and_fails(self):
        """A failed rename reports failure instead of a stale success."""
        tmp, root = make_root([("tui/target/korapy-tui", b"old-binary")])
        self.addCleanup(tmp.cleanup)
        script = self.docker_script(root)
        with mock.patch("os.replace", side_effect=OSError("permission denied")):
            code, _, err = self.run_main(root, script, {"DOCKER": "1"})
        self.assertEqual(code, 1)
        self.assertIn("cannot install", err)
        self.assertEqual((root / "tui" / "target" / "korapy-tui").read_bytes(), b"old-binary")
        self.assertFalse((root / "tui" / "target" / "korapy-tui.tmp").exists())


class NoModuleLaneTest(unittest.TestCase):
    """The module never takes a lane slot itself; the Makefile gates that."""

    def test_no_command_goes_through_the_lane(self):
        tmp, root = make_root([("tui/Cargo.lock", "version = 3\n")])
        self.addCleanup(tmp.cleanup)
        script = Script()
        script.when(start("cargo"), proc(0, ""))
        script.when(start("tui"), proc(0, ""))
        binary = root / "tui" / "target" / "korapy-tui"
        (root / "tui" / "target").mkdir(parents=True, exist_ok=True)
        script.when(lambda argv: argv[:1] == [str(binary)], proc(0, VERSION_LINE + "\n"))
        out = io.StringIO()
        with redirect_stdout(out):
            tuibuild.main(
                [],
                env={},
                root=str(root),
                run=script,
                which=lambda name: "/fake/cargo",
            )
        for argv in script.argv_list():
            self.assertNotIn("lane", argv)


class MakeLaneTest(unittest.TestCase):
    """Only a run with the lane switch set takes a lane slot."""

    def makefile(self):
        return MAKEFILE.read_text(encoding="utf-8")

    def lane_definition(self):
        return next(
            line for line in self.makefile().splitlines() if line.startswith("LANE_TESTS = ")
        )

    def recipe(self, target):
        import re

        match = re.search(r"^%s:.*\n((?:\t.*\n)+)" % target, self.makefile(), re.MULTILINE)
        assert match is not None, "Makefile has no %s target" % target
        return match.group(1)

    def dry_env(self, **overrides):
        env = {
            k: v for k, v in os.environ.items() if k not in ("LANE", "KORAPY_LANE", "KORAPY_AGENT")
        }
        env.update(overrides)
        return env

    def test_the_lane_wrap_reads_the_switch_not_the_marker(self):
        definition = self.lane_definition()
        self.assertIn("korapy lane run --name tests --", definition)
        self.assertIn("LANE", definition)
        self.assertIn("KORAPY_LANE", definition)
        self.assertNotIn("KORAPY_AGENT", definition)

    def test_the_make_variable_wins_over_the_environment(self):
        definition = self.lane_definition()
        self.assertIn("$(filter 1,$(LANE))", definition)

    def test_no_recipe_hardcodes_the_lane(self):
        for line in self.makefile().splitlines():
            if "lane run" in line:
                self.assertTrue(
                    line.startswith("LANE_TESTS = "),
                    "the lane lives in LANE_TESTS only: %r" % line,
                )

    def test_every_lane_command_goes_through_the_wrap(self):
        for target in ("test", "test-pinned", "test-matrix", "tui", "tui-check"):
            with self.subTest(target=target):
                self.assertIn("$(LANE_TESTS)", self.recipe(target))

    def test_tui_builds_through_the_module(self):
        self.assertIn("python -m korapy.tuibuild", self.recipe("tui"))

    def test_dry_run_takes_no_lane_slot_for_a_person(self):
        for target in ("test", "tui", "tui-check"):
            with self.subTest(target=target):
                done = subprocess.run(
                    ["make", "-n", target],
                    cwd=str(ROOT),
                    env=self.dry_env(),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(done.returncode, 0)
                self.assertNotIn("lane run", done.stdout)

    def test_dry_run_takes_a_lane_slot_with_the_environment_switch(self):
        for target in ("test", "tui", "tui-check"):
            with self.subTest(target=target):
                done = subprocess.run(
                    ["make", "-n", target],
                    cwd=str(ROOT),
                    env=self.dry_env(KORAPY_LANE="1"),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(done.returncode, 0)
                self.assertIn("lane run", done.stdout)

    def test_dry_run_takes_a_lane_slot_with_the_make_variable(self):
        done = subprocess.run(
            ["make", "-n", "tui", "LANE=1"],
            cwd=str(ROOT),
            env=self.dry_env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0)
        self.assertIn("lane run", done.stdout)

    def test_lane_zero_forces_no_lane(self):
        done = subprocess.run(
            ["make", "-n", "tui", "LANE=0"],
            cwd=str(ROOT),
            env=self.dry_env(KORAPY_LANE="1"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0)
        self.assertNotIn("lane run", done.stdout)

    def test_the_agent_marker_alone_takes_no_lane_slot(self):
        done = subprocess.run(
            ["make", "-n", "tui"],
            cwd=str(ROOT),
            env=self.dry_env(KORAPY_AGENT="1"),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0)
        self.assertNotIn("lane run", done.stdout)


class ContextSourceTest(unittest.TestCase):
    """The Makefile owns the contexts; the module only splices its argv."""

    def test_the_recipe_passes_the_makefile_contexts(self):
        import re

        match = re.search(r"^tui:.*\n((?:\t.*\n)+)", MAKEFILE.read_text(), re.MULTILINE)
        assert match is not None, "Makefile has no tui target"
        self.assertIn("python -m korapy.tuibuild $(TUI_BUILD_CONTEXTS)", match.group(1))

    def test_the_module_keeps_no_contexts_of_its_own(self):
        self.assertFalse(hasattr(tuibuild, "TUI_BUILD_CONTEXTS"))

    def test_parse_contexts_only_takes_pairs(self):
        self.assertEqual(tuibuild.parse_contexts([]), [])
        self.assertEqual(tuibuild.parse_contexts(list(CONTEXT_ARGV)), CONTEXT_ARGV)
        for argv in (["--bogus"], ["--build-context"], ["--build-context", ""]):
            with self.subTest(argv=argv):
                self.assertIsNone(tuibuild.parse_contexts(argv))


class BuildDocsTest(unittest.TestCase):
    """The lane rule and the build are documented once each, where named."""

    def test_the_lane_section_documents_the_marker_and_the_rule(self):
        text = CONFIG_DOC.read_text(encoding="utf-8").replace("\n", " ")
        self.assertIn("KORAPY_LANE=1", text)
        self.assertIn("KORAPY_AGENT=1", text)
        self.assertIn("KORAPY_PROJECT", text)
        self.assertIn("KORAPY_TICKET", text)
        self.assertEqual(text.count(LANE_SENTENCE), 1)

    def test_the_lane_section_lists_every_covered_target(self):
        text = CONFIG_DOC.read_text(encoding="utf-8").replace("\n", " ")
        for target in ("make test", "make test-pinned", "make test-matrix", "make tui"):
            with self.subTest(target=target):
                self.assertIn(target, text)
        self.assertIn("make tui-check", text)
        self.assertIn("make pre-pr-check", text)

    def test_the_guide_qualifies_the_lane_as_opt_in(self):
        text = GUIDE_DOC.read_text(encoding="utf-8").replace("\n", " ")
        self.assertIn("LANE=1", text)
        self.assertIn("KORAPY_LANE=1", text)
        self.assertIn("only when the lane switch is set", text)
        self.assertIn("without it the command runs at once", text)

    def test_the_design_doc_says_it_in_one_sentence(self):
        self.assertIn(PERSON_SENTENCE, DESIGN_DOC.read_text(encoding="utf-8"))

    def test_the_tui_readme_says_it_in_one_sentence(self):
        self.assertIn(PERSON_SENTENCE, TUI_README.read_text(encoding="utf-8"))

    def test_the_makefile_help_says_it_in_one_sentence(self):
        import re

        match = re.search(r"^tui: ## (.+)$", MAKEFILE.read_text(encoding="utf-8"), re.MULTILINE)
        assert match is not None, "Makefile has no tui help"
        help_text = match.group(1)
        self.assertIn("cargo", help_text)
        self.assertIn("DOCKER=1", help_text)
        self.assertIn("lane", help_text)
        self.assertEqual(help_text.count("."), 1)


if __name__ == "__main__":
    unittest.main()
