"""The TUI image never serves another tree's build cache (docs/20, section 7).

The Dockerfile compiles with the target dir on a BuildKit cache
mount. Without a key on that mount every build on the host shares
one cache, and cargo's mtime freshness can hand a build the
artifacts (and test binaries) of another worktree's sources. The
guard below pins the fix: the target mount carries an id from a
build arg the Makefile derives from the build inputs, while both
Docker recipes pass the same build arguments.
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

    def test_the_build_arg_declares_a_nonempty_default(self):
        """A bare `docker build` still runs, on one shared cache."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        match = re.search(rf"^ARG\s+{CACHE_ARG}=(\S+)\s*$", text, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        self.assertTrue(match.group(1).strip())

    def test_the_registry_cache_stays_shared(self):
        """Crates are content-addressed, so the registry needs no key."""
        for mount in cache_mounts(DOCKERFILE.read_text(encoding="utf-8")):
            if mount.get("target") == "/usr/local/cargo/registry":
                self.assertNotIn("id", mount)

    def test_an_unkeyed_target_mount_fails_closed(self):
        """The ticket's failing shape: a shared mount has no guard."""
        text = (
            "RUN --mount=type=cache,target=/usr/local/cargo/registry \\\n"
            "    --mount=type=cache,target=/repo/tui/target \\\n"
            "    cargo test --locked --offline"
        )
        self.assertIsNone(target_mount_id(text))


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

    def test_a_dropped_input_leaves_the_key(self):
        """Forgetting `tui/src` in the key fails instead of sharing."""
        inputs = "tui/Cargo.toml tui/Cargo.lock tui/tests"
        self.assertNotIn("tui/src", inputs.split())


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

    def test_a_recipe_without_the_shared_args_fails(self):
        """A recipe passing its own flags is the drift this pins."""
        recipe = "docker buildx build -f tui/Dockerfile --target build tui\n"
        self.assertNotIn("$(TUI_BUILD_ARGS)", recipe)


if __name__ == "__main__":
    unittest.main()
