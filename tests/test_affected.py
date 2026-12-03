"""Pre-push test selection: path classes, the import graph, and the plan."""

import unittest

from korapy import affected


def reader(files):
    """A `read` seam over a {path: text} dict; missing reads as None."""

    def read(path):
        return files.get(path)

    return read


FILES = {
    "src/korapy/push.py": "from korapy import checkstamp\nfrom korapy import paths\n",
    "src/korapy/checkstamp.py": "from korapy import paths\n",
    "src/korapy/paths.py": "",
    "src/korapy/launch.py": "from korapy import push\n",
    "tests/test_push.py": "from korapy import checkstamp, push\n",
    "tests/test_checkstamp.py": "from korapy import checkstamp\n",
    "tests/test_launch.py": "from korapy import launch\nfrom tests.test_push import FakeGit\n",
}

MODULES = sorted(FILES)


class PathClasses(unittest.TestCase):
    def test_tests_load_by_discover_pattern(self):
        self.assertTrue(affected.is_test("tests/test_push.py"))
        self.assertFalse(affected.is_test("tests/suiteguard.py"))
        self.assertFalse(affected.is_test("tests/__init__.py"))
        self.assertFalse(affected.is_test("src/korapy/push.py"))

    def test_hooks_are_their_own_sources(self):
        for path in (
            ".githooks/pre-push",
            ".githooks/pre-commit",
            "src/korapy/hooks/pre-push",
            "tests/__init__.py",
            "src/korapy/settings.py",
            "pyproject.toml",
            "Makefile",
        ):
            self.assertTrue(affected.is_hook(path), path)
        self.assertFalse(affected.is_hook("src/korapy/push.py"))
        self.assertFalse(affected.is_hook("docs/guide.md"))

    def test_test_assets_are_the_files_tests_read(self):
        for path in (
            "tests/golden/capacity-report.json",
            "src/korapy/templates/blank/Makefile",
            "src/korapy/templates/python-uv/pyproject.toml",
            "src/korapy/prompts/worker.md",
            "src/korapy/web/next/app.js",
            "src/korapy/overlay_template.md",
        ):
            self.assertTrue(affected.is_test_asset(path), path)
        self.assertFalse(affected.is_test_asset("docs/guide.md"))
        self.assertFalse(affected.is_test_asset("README.md"))
        self.assertFalse(affected.is_test_asset("src/korapy/push.py"))

    def test_module_names(self):
        self.assertEqual(affected.module_name("src/korapy/push.py"), "korapy.push")
        self.assertEqual(affected.module_name("src/korapy/github/board.py"), "korapy.github.board")
        self.assertEqual(affected.module_name("src/korapy/__init__.py"), "korapy")
        self.assertEqual(affected.module_name("tests/test_push.py"), "tests.test_push")
        self.assertIsNone(affected.module_name("scripts/pre_pr_check.py"))
        self.assertIsNone(affected.module_name("docs/guide.md"))


class ImportsOf(unittest.TestCase):
    def test_from_package_names_each_member(self):
        self.assertEqual(
            affected.imports_of("tests.test_push", "from korapy import checkstamp, push\n"),
            {"korapy.checkstamp", "korapy.push"},
        )

    def test_bare_top_level_names_are_not_deps(self):
        self.assertEqual(affected.imports_of("tests.test_a", "import korapy\n"), set())

    def test_from_submodule_names_the_submodule(self):
        imports = affected.imports_of(
            "tests.test_board", "from korapy.github.board import Provisioner\n"
        )
        self.assertIn("korapy.github.board", imports)

    def test_plain_import_names_the_module(self):
        imports = affected.imports_of("tests.test_x", "import korapy.push\n")
        self.assertIn("korapy.push", imports)

    def test_relative_import_resolves_in_tests(self):
        imports = affected.imports_of("tests.test_a", "from . import helper\n")
        self.assertIn("tests.helper", imports)

    def test_relative_import_resolves_in_package(self):
        imports = affected.imports_of("korapy.pkg.mod", "from . import sibling\n")
        self.assertIn("korapy.pkg.sibling", imports)

    def test_stdlib_imports_are_not_project_deps(self):
        self.assertEqual(affected.imports_of("tests.test_a", "import os\nimport re\n"), set())

    def test_unparseable_source_is_a_graph_miss(self):
        self.assertIsNone(affected.imports_of("tests.test_a", "def broken(:\n"))


class BuildGraph(unittest.TestCase):
    def test_graph_maps_every_module(self):
        graph = affected.build_graph(MODULES, reader(FILES))
        self.assertEqual(graph["tests.test_push"], {"korapy.checkstamp", "korapy.push"})

    def test_missing_file_poisons_the_graph(self):
        files = dict(FILES)
        del files["src/korapy/paths.py"]
        self.assertIsNone(affected.build_graph(MODULES, reader(files)))

    def test_unreadable_file_poisons_the_graph(self):
        def read(path):
            raise OSError("gone")

        self.assertIsNone(affected.build_graph(MODULES, read))


class Dependents(unittest.TestCase):
    def setUp(self):
        self.graph = affected.build_graph(MODULES, reader(FILES))

    def test_direct_importers_count(self):
        self.assertEqual(
            affected.dependents(self.graph, "korapy.checkstamp"),
            {"tests.test_push", "tests.test_checkstamp"},
        )

    def test_indirect_importers_do_not_count(self):
        # test_launch imports the changed module only through test_push;
        # that propagation is the takeoff gate's job, not the push gate's.
        self.assertNotIn("tests.test_launch", affected.dependents(self.graph, "korapy.checkstamp"))

    def test_importers_through_a_parent_package_count(self):
        # test_push imports korapy.push, which lives under korapy: a change
        # to the parent still selects it.
        self.assertIn("tests.test_push", affected.dependents(self.graph, "korapy"))

    def test_changed_test_counts_itself(self):
        self.assertIn("tests.test_push", affected.dependents(self.graph, "tests.test_push"))

    def test_unrelated_modules_do_not_count(self):
        self.assertEqual(affected.dependents(self.graph, "korapy.launch"), {"tests.test_launch"})

    def test_non_test_helpers_under_tests_do_not_count(self):
        files = dict(FILES)
        files["tests/helper.py"] = "from korapy import checkstamp\n"
        graph = affected.build_graph([*MODULES, "tests/helper.py"], reader(files))
        self.assertNotIn("tests.helper", affected.dependents(graph, "korapy.checkstamp"))


class Plan(unittest.TestCase):
    def test_docs_only_runs_nothing(self):
        plan = affected.plan(["docs/guide.md", "README.md"], MODULES, reader(FILES))
        self.assertEqual(plan.kind, affected.PLAN_NONE)
        self.assertEqual(plan.modules, ())

    def test_shared_module_runs_everything(self):
        for path in ("tests/__init__.py", "src/korapy/settings.py", ".githooks/pre-push"):
            plan = affected.plan([path], MODULES, reader(FILES))
            self.assertEqual(plan.kind, affected.PLAN_FULL, path)

    def test_test_asset_runs_everything(self):
        for path in (
            "tests/golden/capacity-report.json",
            "src/korapy/templates/blank/Makefile",
            "src/korapy/prompts/worker.md",
            "src/korapy/web/next/app.js",
            "src/korapy/overlay_template.md",
        ):
            plan = affected.plan([path], MODULES, reader(FILES))
            self.assertEqual(plan.kind, affected.PLAN_FULL, path)
            self.assertEqual(plan.modules, ())

    def test_mixed_push_with_an_asset_runs_everything(self):
        plan = affected.plan(
            ["docs/guide.md", "tests/golden/capacity-report.json"], MODULES, reader(FILES)
        )
        self.assertEqual(plan.kind, affected.PLAN_FULL)
        plan = affected.plan(
            ["src/korapy/checkstamp.py", "src/korapy/prompts/worker.md"],
            MODULES,
            reader(FILES),
        )
        self.assertEqual(plan.kind, affected.PLAN_FULL)

    def test_one_source_module_selects_its_tests(self):
        plan = affected.plan(["src/korapy/checkstamp.py"], MODULES, reader(FILES))
        self.assertEqual(plan.kind, affected.PLAN_SUBSET)
        self.assertEqual(plan.modules, ("tests.test_checkstamp", "tests.test_push"))

    def test_unimported_module_selects_no_tests(self):
        files = dict(FILES)
        files["src/korapy/lonely.py"] = ""
        plan = affected.plan(
            ["src/korapy/lonely.py"], [*MODULES, "src/korapy/lonely.py"], reader(files)
        )
        self.assertEqual(plan.kind, affected.PLAN_SUBSET)
        self.assertEqual(plan.modules, ())

    def test_changed_test_selects_itself(self):
        plan = affected.plan(["tests/test_checkstamp.py"], MODULES, reader(FILES))
        self.assertEqual(plan.kind, affected.PLAN_SUBSET)
        self.assertIn("tests.test_checkstamp", plan.modules)

    def test_unmapped_python_runs_everything(self):
        plan = affected.plan(["scripts/pre_pr_check.py"], MODULES, reader(FILES))
        self.assertEqual(plan.kind, affected.PLAN_FULL)

    def test_incomplete_graph_runs_everything(self):
        plan = affected.plan(["src/korapy/push.py"], MODULES, reader({}))
        self.assertEqual(plan.kind, affected.PLAN_FULL)

    def test_report_is_one_line(self):
        plan = affected.plan(["src/korapy/checkstamp.py"], MODULES, reader(FILES))
        self.assertEqual(affected.report(plan), "subset tests.test_checkstamp tests.test_push")
        none = affected.plan(["docs/guide.md"], MODULES, reader(FILES))
        self.assertTrue(affected.report(none).startswith("none "))
        full = affected.plan(["Makefile"], MODULES, reader(FILES))
        self.assertTrue(affected.report(full).startswith("full "))


if __name__ == "__main__":
    unittest.main()
