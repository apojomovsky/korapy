"""The release artifacts (`make dist`): wheel, sdist and checksums.

`make dist` runs against a throwaway copy of the tree (a filtered copy,
committed in a scratch git repo), so the suite never writes `dist/` into
the real checkout and never touches the real tree. The copy is built,
its SHA256SUMS is re-verified with `hashlib`, the wheel is installed
into a scratch venv, and `korapy --version`, `korapy deps` and one
dashboard request run from it, proving the package data (web assets,
`system_deps.toml`, templates, prompts) ships inside the wheel.

Only loopback and local paths are touched: `git` runs against the
scratch repo, and the dashboard binds 127.0.0.1 with its state under
temp dirs. Every `uv` call runs with `UV_OFFLINE=1` and an isolated
`UV_CACHE_DIR` under the scratch root, so the test proves hermeticity
where the toolchain is cached and fails closed instead of phoning home
otherwise.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

from korapy import version

from .test_hooks import clean_env

ROOT = Path(__file__).resolve().parent.parent
MAKEFILE = (ROOT / "Makefile").read_text(encoding="utf-8")

COPY_IGNORE = (".venv", ".git", ".worktrees", "dist", ".cache", "__pycache__", "target")

#: Package data the wheel must carry for the installed tool to work.
WHEEL_DATA = (
    "korapy/system_deps.toml",
    "korapy/web/next/index.html",
    "korapy/web/api.js",
    "korapy/prompts/worker.md",
    "korapy/templates/blank/Makefile",
    "korapy/templates/python-uv/pyproject.toml",
)

#: Canned answers for the probes `korapy deps` runs that the suite guards
#: (gh, docker, systemd, loginctl, omp, muse, tailscale): shell scripts
#: that print a passing version and exit 0, so the scratch run touches no
#: real service. uv, git, make and curl answer for themselves. `systemctl`
#: is not a deps probe: it fakes the empty manager instead, because the
#: packaged server builds its snapshot in the background at startup and
#: the unit listing must read an empty fleet, never the host's agents.
FAKE_PROBES = {
    "gh": "gh version 2.102.0 (test-double)",
    "docker": "29.9.0",
    "systemd-run": "systemd 255 (test-double)",
    "loginctl": "Linger=yes",
    "omp": "18.12.6",
    "muse": "1.4.14",
    "tailscale": "1.80.0",
}


def write_fake_probes(directory):
    """One executable script per guarded probe, printing its canned answer."""
    directory.mkdir(parents=True, exist_ok=True)
    for name, answer in FAKE_PROBES.items():
        script = directory / name
        script.write_text(f"#!/bin/sh\necho '{answer}'\n", encoding="utf-8")
        script.chmod(0o755)
    script = directory / "systemctl"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    return directory


BUILD_TIMEOUT_S = 300
RUN_TIMEOUT_S = 60


def offline_env(root):
    """`clean_env` plus an offline, isolated uv setup under `root`.

    `UV_PYTHON` names the interpreter already running the suite: the
    suite redirects HOME and the XDG dirs to per-run empty dirs, so
    uv's managed interpreters are invisible in here, and the scratch
    copy's `.python-version` pin may name an interpreter no search
    finds. Reusing the running interpreter needs no discovery and no
    download, on any matrix leg.
    """
    env = clean_env()
    env["UV_OFFLINE"] = "1"
    env["UV_PYTHON"] = sys.executable
    cache = Path(root) / "uv-cache"
    cache.mkdir(parents=True, exist_ok=True)
    env["UV_CACHE_DIR"] = str(cache)
    return env


def run(argv, cwd, env=None, timeout=RUN_TIMEOUT_S):
    """Run `argv` in `cwd`, returning the completed process."""
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env or clean_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class MakeDist(unittest.TestCase):
    """`make dist` on a scratch copy, installed and run from a scratch venv."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="korapy-dist-")
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.copy = cls.root / "tree"
        shutil.copytree(ROOT, cls.copy, ignore=shutil.ignore_patterns(*COPY_IGNORE))
        assert run(["git", "init", "-q", "-b", "master", "."], cls.copy).returncode == 0
        assert run(["git", "add", "-A"], cls.copy).returncode == 0
        committed = run(["git", "commit", "-q", "-m", "chore: scratch tree"], cls.copy)
        assert committed.returncode == 0, committed.stderr
        head = run(["git", "rev-parse", "HEAD"], cls.copy)
        assert head.returncode == 0
        cls.head = head.stdout.strip()
        stale_dist = cls.copy / "dist"
        stale_dist.mkdir(parents=True, exist_ok=True)
        cls.stale_names = [
            "korapy-0.0.0-py3-none-any.whl",
            "korapy-0.0.0.tar.gz",
        ]
        for name in (*cls.stale_names, "SHA256SUMS"):
            (stale_dist / name).write_bytes(b"stale artifact from a previous version\n")
        text = (cls.copy / "pyproject.toml").read_text(encoding="utf-8")
        parsed = version.parse_version(text)
        assert parsed is not None
        cls.version = version.format_version(parsed)
        build_env = offline_env(cls.root)
        built = run(["make", "dist"], cls.copy, env=build_env, timeout=BUILD_TIMEOUT_S)
        assert built.returncode == 0, built.stderr[-2000:]
        cls.dist = cls.copy / "dist"
        cls.wheel = cls.dist / f"korapy-{cls.version}-py3-none-any.whl"
        cls.sdist = cls.dist / f"korapy-{cls.version}.tar.gz"
        cls.venv = cls.root / "scratch"
        venv = run(["uv", "venv", str(cls.venv)], cls.copy, env=build_env, timeout=BUILD_TIMEOUT_S)
        assert venv.returncode == 0, venv.stderr[-2000:]
        cls.korapy = str(cls.venv / "bin" / "korapy")
        installed = run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(cls.venv / "bin" / "python"),
                str(cls.wheel),
            ],
            cls.copy,
            env=build_env,
            timeout=BUILD_TIMEOUT_S,
        )
        assert installed.returncode == 0, installed.stderr[-2000:]
        cls.state = cls.root / "state"
        cls.state.mkdir()
        cls.env = offline_env(cls.root)
        fakebin = write_fake_probes(cls.root / "fakebin")
        cls.env["PATH"] = str(fakebin) + os.pathsep + cls.env.get("PATH", "")
        cls.env["PYTHONUNBUFFERED"] = "1"
        cls.env["KORAPY_STATE"] = str(cls.state)
        for var in ("KORAPY_SESSIONS", "KORAPY_CONFIG", "KORAPY_CACHE"):
            path = cls.root / var.lower()
            path.mkdir()
            cls.env[var] = str(path)

    def test_the_makefile_dist_target_builds_with_uv_and_sums(self):
        """The drift guard: `make dist` stays a uv build plus SHA256SUMS."""
        match = re.search(r"^dist:.*\n((?:\t.*\n)+)", MAKEFILE, re.MULTILINE)
        self.assertIsNotNone(match)
        assert match is not None
        recipe = match.group(1)
        for token in ("uv build", "sha256sum", "SHA256SUMS", "_build_info"):
            self.assertIn(token, recipe)
        self.assertIn("dist/korapy-", recipe)

    def test_the_wheel_and_sdist_are_built(self):
        self.assertTrue(self.wheel.is_file())
        self.assertTrue(self.sdist.is_file())

    def test_stale_artifacts_do_not_survive_the_build(self):
        """A previous version's artifacts left in `dist/` are cleaned first."""
        for name in self.stale_names:
            self.assertFalse((self.dist / name).exists(), name)
        sums = (self.dist / "SHA256SUMS").read_bytes()
        self.assertNotIn(b"stale artifact", sums)
        names = sorted(p.name for p in self.dist.iterdir() if p.name != ".gitignore")
        self.assertEqual(names, sorted([self.wheel.name, self.sdist.name, "SHA256SUMS"]))

    def test_sha256sums_verifies_both_artifacts(self):
        sums = (self.dist / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(sums), 2)
        for line in sums:
            digest, name = line.split()
            self.assertEqual(len(digest), 64)
            path = self.dist / name
            self.assertTrue(path.is_file(), name)
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)

    def test_the_wheel_carries_the_package_data(self):
        with zipfile.ZipFile(self.wheel) as archive:
            names = set(archive.namelist())
        for member in WHEEL_DATA:
            with self.subTest(member=member):
                self.assertIn(member, names)

    def test_the_wheel_contains_no_tui_member(self):
        """The TUI ships separately (docs/20, T6): no `tui/` in the wheel."""
        with zipfile.ZipFile(self.wheel) as archive:
            stray = [name for name in archive.namelist() if "tui" in name.split("/")]
        self.assertEqual(stray, [])

    def test_the_sdist_contains_no_tui_member(self):
        """The TUI ships separately (docs/20, T6): no `tui/` in the sdist."""
        with tarfile.open(self.sdist, "r:gz") as archive:
            stray = [name for name in archive.getnames() if "tui" in name.split("/")]
        self.assertEqual(stray, [])

    def test_the_wheel_carries_the_build_commit(self):
        with zipfile.ZipFile(self.wheel) as archive:
            baked = archive.read("korapy/_build_info.py").decode("utf-8")
        self.assertIn(self.head, baked)

    def test_the_sdist_carries_the_build_commit(self):
        with tarfile.open(self.sdist, "r:gz") as archive:
            names = archive.getnames()
        self.assertTrue(any(name.endswith("korapy/_build_info.py") for name in names), names[:5])

    def test_the_build_stamp_is_removed_after_the_build(self):
        self.assertFalse((self.copy / "src" / "korapy" / "_build_info.py").exists())
        proc = run(["git", "status", "--porcelain"], self.copy)
        self.assertNotIn("_build_info", proc.stdout)

    def test_version_names_the_release_and_the_build_commit(self):
        proc = run([self.korapy, "--version"], self.root, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"korapy {self.version} (commit {self.head})", proc.stdout.strip())

    def test_deps_runs_off_the_packaged_toml(self):
        """`deps` loads `system_deps.toml` from the wheel and passes.

        Every probe answers (the guarded ones through the canned fakes),
        so exit 0 means the toml, its probes and the report all ran from
        the wheel; a missing toml would crash with a traceback instead.
        """
        proc = run([self.korapy, "deps"], self.root, env=self.env)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertIn("ok", proc.stdout)
        self.assertIn("uv", proc.stdout)

    def test_one_dashboard_request_serves_the_packaged_assets(self):
        server = subprocess.Popen(
            [self.korapy, "serve", "--port", "0"],
            cwd=self.root,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(_stop, server)
        url = _wait_for_url(server, timeout=RUN_TIMEOUT_S)
        with urllib.request.urlopen(url, timeout=30) as response:
            body = response.read()
            self.assertEqual(response.status, 200)
        self.assertIn(b"<!DOCTYPE html>", body)


def _wait_for_url(server, timeout):
    """The dashboard URL the server prints, read off its stdout."""
    import select
    import time

    started = time.time()
    while time.time() - started < timeout:
        assert server.poll() is None, "the dashboard server exited early"
        assert server.stdout is not None
        ready, _, _ = select.select([server.stdout], [], [], 1.0)
        if not ready:
            continue
        line = server.stdout.readline()
        found = re.search(r"http://127\.0\.0\.1:\d+/", line)
        if found:
            return found.group(0)
    raise AssertionError("the dashboard server printed no URL")


def _stop(server):
    try:
        server.terminate()
        server.wait(timeout=30)
    except Exception:
        server.kill()
    if server.stdout is not None:
        server.stdout.close()


if __name__ == "__main__":
    unittest.main()
