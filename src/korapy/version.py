"""The package version and the commit it was built from.

`pyproject.toml` is the single source of the version number: the build
backend copies it into the installed metadata, and this module reads it
back (from the metadata when installed, from the file in a bare source
tree). Nothing else in the tree repeats the number, and
`tests/test_version.py` pins the two readings to the `pyproject` literal.

The commit answers "what source built this": `make dist` writes it into
`korapy._build_info` (untracked, generated at build time, deleted after
the build, so the tree stays clean) before calling `uv build`, and both
artifacts carry it. In a checkout there is no baked file, so the git
HEAD of this tree answers instead. When neither exists the commit reads
`unknown`, never a guess.
"""

import importlib
import importlib.metadata
import os
import re
import subprocess

#: `version = "X.Y.Z"` in `[project]`: the only version literal in the tree.
VERSION_PATTERN = re.compile(r'^version\s*=\s*"(\d+)\.(\d+)\.(\d+)"\s*$', re.MULTILINE)

#: The `[project]` header: the only section holding the version literal.
PROJECT_HEADER_RE = re.compile(r"^\[project\]\s*$", re.MULTILINE)

#: Any section header: the next one after `[project]` ends its section.
SECTION_HEADER_RE = re.compile(r"^\[[^\]]+\]\s*$", re.MULTILINE)

#: What `build_commit` reports when no commit is known.
UNKNOWN = "unknown"


def project_span(text):
    """`(start, end)` of the `[project]` section body in `text`, or None.

    Pure: `start` is where the `[project]` header line ends, `end`
    where the next section starts (or the end of `text`). Readers and
    writers go through it, so the read and the bump can never disagree
    about which `version = ` line is the version.
    """
    header = PROJECT_HEADER_RE.search(text or "")
    if header is None:
        return None
    rest = (text or "")[header.end() :]
    stop = SECTION_HEADER_RE.search(rest)
    end = header.end() + (stop.start() if stop else len(rest))
    return header.end(), end


def parse_version(text):
    """The `(major, minor, patch)` triple in `text`, or None.

    Pure: `text` is `pyproject.toml` content, and only the `version =
    "X.Y.Z"` line inside the `[project]` section counts. A version pin
    in any other section is ignored.
    """
    span = project_span(text)
    if span is None:
        return None
    match = VERSION_PATTERN.search((text or "")[span[0] : span[1]])
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def format_version(triple):
    """`X.Y.Z` for a parsed triple."""
    return ".".join(str(part) for part in triple)


def installed_version(distribution="korapy"):
    """The installed metadata version, or None when not installed."""
    try:
        return importlib.metadata.version(distribution)
    except importlib.metadata.PackageNotFoundError:
        return None


def tree_root():
    """The checkout root holding `pyproject.toml`, from this file's place."""
    here = os.path.abspath(__file__)
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def pyproject_text(root=None):
    """The `pyproject.toml` text beside the tree, or "" when unreadable."""
    path = os.path.join(tree_root() if root is None else root, "pyproject.toml")
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def select_version(installed, text):
    """The one version: installed metadata wins, else the pyproject literal.

    Pure: `installed` is the metadata version (None when not installed)
    and `text` the `pyproject.toml` content. `UNKNOWN` only when both
    are missing, which means neither an install nor a source tree.
    """
    if installed:
        return installed
    parsed = parse_version(text)
    if parsed is not None:
        return format_version(parsed)
    return UNKNOWN


def package_version():
    """The package version, resolved here only."""
    return select_version(installed_version(), pyproject_text())


def load_build_info(load=None):
    """The baked `BUILD_COMMIT` from `make dist`, or None.

    `load` injects the import for tests; the production default imports
    `korapy._build_info`, which exists only inside built artifacts.
    Anything unexpected (a missing module, a non-string) reads as None.
    """
    try:
        module = (load or importlib.import_module)("korapy._build_info")
    except ImportError:
        return None
    commit = getattr(module, "BUILD_COMMIT", None)
    return commit if isinstance(commit, str) and commit else None


def run_git_head(top, run=None):
    """The git HEAD of `top`, or None when git cannot answer.

    `run` injects the subprocess call for tests; the production default
    runs `git rev-parse HEAD` in `top` with a clean environment, so a
    checkout answers with its own commit whatever the caller's cwd is.
    """
    from korapy import gitenv

    if run is None:

        def run(args, cwd):
            return subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                env=gitenv.clean_env(),
            )

    try:
        proc = run(("rev-parse", "HEAD"), top)
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    head = (proc.stdout or "").strip()
    return head or None


def git_head(top=None):
    """The git HEAD of this tree, or None when git cannot answer."""
    return run_git_head(tree_root() if top is None else top)


def select_commit(baked, head):
    """The commit to report: the baked build commit, else git HEAD.

    Pure: `baked` is the artifact's build commit (None in a checkout),
    `head` the tree's git HEAD (None outside git). None only when both
    are missing; the caller renders that as `unknown`.
    """
    return baked or head or None


def build_commit():
    """The commit this package was built from, resolved here only."""
    baked = load_build_info()
    if baked:
        return baked
    return git_head()


def version_line(version=None, commit=None):
    """`korapy X.Y.Z (commit <sha>)`, the `--version` output, pure."""
    shown_version = version or package_version()
    shown_commit = commit if commit else UNKNOWN
    return f"korapy {shown_version} (commit {shown_commit})"


def describe():
    """The `--version` line for this package: version plus build commit."""
    return version_line(package_version(), build_commit())
