"""The TUI image never serves another tree's build cache (docs/20, section 7).

The Dockerfile used to compile with the crate target dir on a
BuildKit cache mount. That mount was shared by every build on the
host, and cargo's mtime freshness could hand a build the compiled
artifacts (and test binaries) of another worktree's sources. The
fix drops the target mount entirely: each image build compiles
from its own COPY'd sources, and only the crate registry stays
cached (content-addressed downloads, safe to share). The guards
below pin that: no mount may touch the crate target dir, and only
the registry stays cached. The shared build contexts the Docker
recipes take live in `test_tui_contract.py` (`TuiImageGate`) and
`test_tuibuild.py` (`ContextSourceTest`), not here.
"""

import re
import unittest
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = ROOT / "tui" / "Dockerfile"
MAKEFILE = ROOT / "Makefile"

TARGET_DIR = "/repo/tui/target"
REGISTRY_DIR = "/usr/local/cargo/registry"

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


def normalized_target(target):
    """Lexically resolve a mount target for comparison.

    PurePosixPath collapses duplicate slashes and dot segments
    but keeps parent segments, so resolve `name/..` pairs by
    walking parts. A `..` above the root stays at the root, the
    way an absolute mount target does.
    """
    parts = PurePosixPath(target or "").parts
    absolute = PurePosixPath(target or "").is_absolute()
    kept: list[str] = []
    for part in parts:
        if part in ("", "/", "."):
            continue
        if part == "..":
            if kept and kept[-1] != "..":
                kept.pop()
            elif not absolute:
                kept.append("..")
            continue
        kept.append(part)
    if absolute:
        return PurePosixPath("/" + "/".join(kept)) if kept else PurePosixPath("/")
    return PurePosixPath("/".join(kept)) if kept else PurePosixPath(".")


def target_mounts(text):
    """Cache mounts touching the crate target dir, if any.

    The target spelling is normalized lexically: a trailing
    slash, doubled slashes, dot segments, or parent segments name
    the same directory to BuildKit but a different string, so
    compare resolved paths instead of raw strings.
    """
    want = normalized_target(TARGET_DIR)
    return [
        mount
        for mount in cache_mounts(text)
        if normalized_target(mount.get("target") or "") == want
    ]


class TuiCacheIsolation(unittest.TestCase):
    """No build reuses compiled artifacts from another tree."""

    def test_no_cache_mount_touches_the_target_dir(self):
        """The crate target dir builds fresh from COPY'd sources."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertEqual(target_mounts(text), [])

    def test_a_readded_target_mount_fails(self):
        """The ticket's failing scenario: the mount comes back."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        anchor = f"--mount=type=cache,target={REGISTRY_DIR}"
        self.assertIn(anchor, text)
        spellings = (
            TARGET_DIR,
            f"{TARGET_DIR}/",
            "/repo/tui//target",
            "/repo/./tui/target",
            "/repo/tui/../tui/target",
            "/repo/../repo/tui/target",
            "/repo/x/../../repo/tui/target",
        )
        for spelling in spellings:
            with self.subTest(spelling=f"target={spelling}"):
                poisoned = text.replace(
                    anchor,
                    f"{anchor} \\\n    --mount=type=cache,target={spelling}",
                    1,
                )
                self.assertNotEqual(poisoned, text)
                self.assertNotEqual(target_mounts(poisoned), [])

    def test_the_registry_cache_stays_shared(self):
        """Only the registry is cached; crates are content-addressed."""
        mounts = cache_mounts(DOCKERFILE.read_text(encoding="utf-8"))
        self.assertEqual(len(mounts), 1)
        self.assertEqual(mounts[0].get("target"), REGISTRY_DIR)
        self.assertNotIn("id", mounts[0])

    def test_the_dockerfile_says_why_there_is_no_target_mount(self):
        """The next reader must not re-add the mount as an optimization."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        self.assertIn("another worktree", text)

    def test_no_cache_key_machinery_survives(self):
        """The key, its arg and its hashing helper are deleted, not dead."""
        for path in (DOCKERFILE, MAKEFILE):
            text = path.read_text(encoding="utf-8")
            for name in ("TUI_TARGET_CACHE_ID", "TUI_IMAGE_INPUTS", "TUI_BUILD_ARGS"):
                with self.subTest(path=path.name, name=name):
                    self.assertNotIn(name, text)


if __name__ == "__main__":
    unittest.main()
