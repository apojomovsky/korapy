"""The TUI image never serves another tree's build cache (docs/20, section 7).

The Dockerfile compiles with the target dir on a BuildKit cache
mount. Without a key on that mount every build on the host shares
one cache, and cargo's mtime freshness can hand a build the
artifacts (and test binaries) of another worktree's sources. The
guard below pins the fix: the target mount carries an id from a
build arg the Makefile derives from the build inputs, while both
Docker recipes pass the same build arguments. A bare `docker build`
without the arg fails in the build step instead of reusing another
tree's cache.
"""

import re
import unittest
from pathlib import Path

from tests import test_tui_contract as contract

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "tui" / "Dockerfile"
MAKEFILE = ROOT / "Makefile"

CACHE_ARG = "TUI_TARGET_CACHE_ID"

#: Every repo file compiled or read into the image build, each named
#: the way the Makefile hash must spell it so a rename fails here
#: instead of silently leaving that input out of the cache key.
HASHED_INPUTS = (
    "tui/Cargo.toml",
    "tui/Cargo.lock",
    "tui/README.md",
    "tui/src",
    "tui/tests",
    "docs/assets/dashboard-fixture.json",
    "src/korapy/web/next/words.js",
    "src/korapy/web/next/home.js",
)

MOUNT_FLAG = re.compile(r"--mount=(\S+)")
MOUNT_OPTION = re.compile(r"(\w[\w-]*)=([^,]+)")


def cache_mounts(text):
    """Each cache mount's options in one Dockerfile RUN block."""
    joined = text.replace("\\\n", " ")
    mounts = []
    for match in MOUNT_FLAG.finditer(joined):
        options = dict(MOUNT_OPTION.findall(match.group(1)))
        if options.get("type") == "cache":
            mounts.append(options)
    return mounts


def target_mount_id(text):
    """The id on the mount of the crate target dir, or None."""
    for mount in cache_mounts(text):
        if mount.get("target") == "/repo/tui/target":
            return mount.get("id")
    raise AssertionError("no cache mount on /repo/tui/target")


class TuiCacheIsolation(unittest.TestCase):
    """The target cache is keyed, so trees never share artifacts."""

    def test_the_target_mount_is_keyed_by_a_build_arg(self):
        """The target mount id expands the cache-key build arg."""
        mount_id = target_mount_id(DOCKERFILE.read_text(encoding="utf-8"))
        self.assertIsNotNone(mount_id)
        assert mount_id is not None
        self.assertIn(CACHE_ARG, mount_id)

    def test_a_bare_build_fails_closed_without_the_key(self):
        """No key arg, no cargo: the default is empty and guarded."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        match = re.search(rf"^ARG\s+{CACHE_ARG}=(\S*)\s*$", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match.group(1).strip(), "")
        guard = f'test -n "${CACHE_ARG}"'
        self.assertIn(guard, text)
        chained = re.search(r"exit 1; \} &&\s*\\\n\s*cargo fetch", text)
        self.assertIsNotNone(chained)
        assert chained is not None
        self.assertLess(text.index(guard), chained.start())

    def test_the_registry_cache_stays_shared(self):
        """Crates are content-addressed, so the registry needs no key."""
        for mount in cache_mounts(DOCKERFILE.read_text(encoding="utf-8")):
            if mount.get("target") == "/usr/local/cargo/registry":
                self.assertNotIn("id", mount)


def key_input_paths(text):
    """The `find` roots the Makefile hashes for the cache key."""
    match = re.search(r"^TUI_IMAGE_INPUTS\s*=\s*\$\(shell find (.+?) -type f", text, re.MULTILINE)
    if match is None:
        raise AssertionError("Makefile has no TUI_IMAGE_INPUTS find list")
    return match.group(1).split()


def uncovered_key_inputs(carried, inputs):
    """Carried paths no key input covers, in either direction.

    A key input covers a carried dir it sits under (a file the key
    names inside a copied tree) as well as a carried path under a
    key input dir, so either spelling of the same tree stays green.
    """
    missing = set()
    for path in carried:
        if any(
            path == root or path.startswith(root + "/") or root.startswith(path + "/")
            for root in inputs
        ):
            continue
        missing.add(path)
    return missing


class TuiCacheKey(unittest.TestCase):
    """The key derives from the build inputs, in exactly one place."""

    def test_the_key_hashes_every_build_input(self):
        """Each compiled or read-in file feeds the cache-key hash."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(rf"^{CACHE_ARG}\s*=\s*(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        definition = match.group(1)
        self.assertIn("sha256sum", definition)
        key_inputs = re.search(r"^TUI_IMAGE_INPUTS\s*=\s*(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(key_inputs)
        assert key_inputs is not None
        for hashed in HASHED_INPUTS:
            with self.subTest(input=hashed):
                self.assertIn(hashed, key_inputs.group(1))

    def test_the_key_is_the_only_cache_id_resolver(self):
        """No second recipe or file derives its own target cache id."""
        text = MAKEFILE.read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(rf"^{CACHE_ARG}\s*=", text, re.MULTILINE)), 1)
        self.assertNotIn("cargo clean", text)

    def test_key_inputs_exist_on_disk(self):
        """A renamed input root fails here, not as a weaker key."""
        for root in key_input_paths(MAKEFILE.read_text(encoding="utf-8")):
            with self.subTest(root=root):
                self.assertTrue((ROOT / root).exists(), f"key input missing: {root}")

    def test_every_carried_path_is_covered_by_the_key(self):
        """The reverse direction: no image input escapes the hash."""
        carried = contract.dockerfile_carried(DOCKERFILE.read_text(encoding="utf-8"))
        inputs = key_input_paths(MAKEFILE.read_text(encoding="utf-8"))
        self.assertEqual(uncovered_key_inputs(carried, inputs), set())

    def test_a_new_copy_without_a_key_input_fails(self):
        """A new image input lands in the key or fails here first."""
        text = DOCKERFILE.read_text(encoding="utf-8") + "COPY extra.json ./\n"
        carried = contract.dockerfile_carried(text)
        inputs = key_input_paths(MAKEFILE.read_text(encoding="utf-8"))
        self.assertEqual(uncovered_key_inputs(carried, inputs), {"tui/extra.json"})


class TuiCacheArgs(unittest.TestCase):
    """`make tui` and `make tui-check` build with the same arguments."""

    def test_both_docker_recipes_pass_the_same_build_args(self):
        """One shared variable, so the two recipes cannot drift."""
        text = MAKEFILE.read_text(encoding="utf-8")
        match = re.search(r"^TUI_BUILD_ARGS\s*=\s*(.+)$", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertIn(f"--build-arg {CACHE_ARG}=", match.group(1))
        for target in ("tui", "tui-check"):
            with self.subTest(target=target):
                self.assertIn("$(TUI_BUILD_ARGS)", contract.make_recipe(target))


if __name__ == "__main__":
    unittest.main()
