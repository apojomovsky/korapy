"""Real-terminal smoke test for the TUI (docs/20).

Spawns the built ``tui/target/korapy-tui`` binary on an 80x24 pty
against a loopback stub server serving the committed dashboard
fixture, then proves the binary really takes the terminal: the
alternate-screen escape is emitted, ``j``/``p``/``q`` act without
Enter, ``q`` exits 0, and raw mode is off with the cursor shown
after exit. A second case presses ``r`` with a long poll interval
and proves a direct snapshot read follows within one second. A
cold-start case launches against a dead port and proves the
header number walks the backoff (2 s, then 4 s) instead of
repeating the bare interval. A private-server case runs the
binary inside a real tmux server (scratch socket, empty config),
presses ``y`` on a Decision and proves ``tmux show-buffer``
holds the ticket URL. A second private-server case sets
``set-clipboard off`` and proves the prompt row says unverified
while the buffer still holds the URL. A wedged-server
case puts a ``sleep 5`` stub named ``tmux`` on PATH with
``$TMUX`` set and proves an Esc 0.1 s after ``y`` still quits
through ``q`` in under 1.4 s, below the 1.5 s seam bound.
Two startup-query cases pin the OSC 11 background detection:
a terminal that answers with a light background selects the
light theme with no search line opening and no echoed reply
bytes on the screen, and a terminal that never answers still
starts on the query budget and falls back to dark.
Standard library only (``pty``, ``os``
and friends).

Skips with a message when the binary is missing (``make tui``
builds it) or when tmux is not installed; ``make tui-check``
runs this after the build. A binary older than the TUI sources
fails every case up front instead of testing stale code: run
``make tui`` first.
"""

import fcntl
import http.server
import json
import os
import pty
import re
import select
import shutil
import signal
import stat
import struct
import subprocess
import tempfile
import termios
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from korapy import shipgate

ROOT = Path(__file__).resolve().parent.parent
BINARY = ROOT / "tui" / "target" / "korapy-tui"
FIXTURE = ROOT / "docs" / "assets" / "dashboard-fixture.json"
CONSTANTS = ROOT / "tui" / "src" / "constants.rs"


def built_pair():
    """The API and schema pair the TUI binary was built against.

    Read from `tui/src/constants.rs` (the same file
    `tests/test_tui_contract.py` pins to the server), so a version
    bump cannot rot a literal here.
    """
    text = CONSTANTS.read_text(encoding="utf-8")
    api = re.search(r"BUILT_API_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    schema = re.search(r"BUILT_SCHEMA_VERSION\s*:\s*u\w+\s*=\s*(\d+)", text)
    assert api is not None, "BUILT_API_VERSION missing in constants.rs"
    assert schema is not None, "BUILT_SCHEMA_VERSION missing in constants.rs"
    return int(api.group(1)), int(schema.group(1))


ENTER_ALTERNATE = b"\x1b[?1049h"
LEAVE_ALTERNATE = b"\x1b[?1049l"
SHOW_CURSOR = b"\x1b[?25h"
OSC11_QUERY = b"\x1b]11;?"


def _tui_sources():
    """Every file the smoke binary builds from: the crate sources
    plus its manifests. The served fixture is not one (the stub
    reads it at runtime), so editing it alone never stales the
    binary."""
    src = ROOT / "tui" / "src"
    files = sorted(src.rglob("*.rs"))
    for name in ("Cargo.toml", "Cargo.lock"):
        manifest = ROOT / "tui" / name
        if manifest.is_file():
            files.append(manifest)
    return files


def binary_freshness(binary, sources):
    """Whether ``binary`` is newer than every file in ``sources``.

    Returns ``(True, "")`` when fresh, else ``(False, reason)`` naming
    the missing binary or the newer source. Pure over paths, so tests
    pin it with scratch files instead of the real tree.
    """
    if not binary.is_file():
        return False, f"{binary} missing: run `make tui` first"
    try:
        built_at = binary.stat().st_mtime
    except OSError as exc:
        return False, f"cannot stat {binary}: {exc}"
    for source in sources:
        try:
            edited_at = source.stat().st_mtime
        except OSError:
            continue
        if edited_at > built_at:
            return False, f"{source} is newer than {binary}: run `make tui` first"
    return True, ""


class StubHandler(http.server.BaseHTTPRequestHandler):
    """Serve the version, snapshot and peek routes from memory."""

    server_version = "stub"
    snapshot_body = FIXTURE.read_bytes()

    # The built-for pair in tui/src/constants.rs: the stub must
    # advertise the schema the binary was built for, or the app
    # parks in its sticky schema warning and no outage sentence
    # ever flips the header (see test_header_names_a_dead_server).
    def _fresh_snapshot(self):
        # A live server builds the snapshot now; the fixture's build
        # time is its last edit, weeks back. Serve it with a current
        # `now` so the TUI stamps an honest, readable copy instead of
        # one the next start must ignore as older than 7 days.
        doc = json.loads(self.snapshot_body)
        header = doc.get("fleet_header")
        if isinstance(header, dict):
            header["now"] = time.time()
        return json.dumps(doc).encode()

    # The version route reports the schema of the fixture snapshot it
    # serves (with the API the binary was built against, which the
    # fixture does not carry): a stale literal would warn for the
    # whole run and pin the warm-outage case on its warning footer.
    version_body = (
        '{"api":%d,"schema_version":%d}'
        % (built_pair()[0], json.loads(snapshot_body)["schema_version"])
    ).encode()
    peek_body = (
        b'{"peek": {"state": "ready", "lines": [{"at": "t", "kind": "says", "text": "x"}], '
        b'"truncated": false}}'
    )

    def _send_json(self, data):
        # A killed TUI may drop the socket mid-write; that race is
        # the test ending, never a stub failure.
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/v1/version":
            self._send_json(self.version_body)
        elif self.path == "/v1/snapshot":
            self._send_json(self._fresh_snapshot())
        elif self.path.startswith("/v1/peek"):
            self._send_json(self.peek_body)
        else:
            self.send_error(404)

    def log_message(self, format, *args):  # noqa: A002 - stdlib override keeps the name
        pass


def read_until(master, needle, timeout_s=None, initial=b""):
    """Read from the pty until ``needle`` appears or time runs out.

    Returns only the bytes read by this call, so a test can prove
    a sentence disappeared after a point instead of matching
    output from before it. ``initial`` carries the tail already
    seen by an earlier wait into the match, so a needle split
    across the two reads still matches. The bound scales with the
    measured load average through `shipgate.smoke_timeout`, so a
    loaded host waits longer instead of timing out on slow panes.
    """
    timeout_s = shipgate.smoke_timeout(20.0 if timeout_s is None else timeout_s)
    seen = b""
    window = bytes(initial)
    deadline = time.monotonic() + timeout_s
    while needle not in window:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"timed out waiting for {needle!r}; saw {window[-200:]!r}")
        ready, _, _ = select.select([master], [], [], remaining)
        if not ready:
            raise AssertionError(f"timed out waiting for {needle!r}; saw {window[-200:]!r}")
        try:
            chunk = os.read(master, 65536)
        except OSError:
            raise AssertionError(f"pty closed before {needle!r}; saw {window[-200:]!r}")
        if not chunk:
            raise AssertionError(f"pty EOF before {needle!r}; saw {window[-200:]!r}")
        seen += chunk
        window += chunk
    return seen


def read_until_redrawn_digit(master, digit, timeout_s=None):
    """Read until the header countdown repaints to ``digit``.

    ratatui repaints only the changed digit cell on a tick, so the
    full sentence never re-emits after the first draw: the evidence
    is the styled digit write itself (an SGR sequence, the digit,
    then the reset). The bound scales once inside `read_until`:
    scaling it here too would scale the already-scaled bound again.
    """
    needle = b"m" + str(digit).encode() + b"\x1b["
    return read_until(master, needle, timeout_s=timeout_s)


def gap_pattern(text):
    """A regex matching ``text`` with SGR/cursor-move gaps tolerated.

    The diff painter only repaints changed cells, so a sentence can
    reach the screen split anywhere: a same-styled cell skipped
    (even a space, when a cursor jump lands past it), a run boundary
    crossed mid-word. The pattern allows gap sequences between every
    two content bytes and lets spaces go missing, the way the detail
    command pattern below tolerates per-cell SGR.
    """
    gap = rb"(?:\x1b\[[0-9;:?]*[ -/]*[@-~])*"
    sep = rb"(?: |\x1b\[[0-9;:?]*[ -/]*[@-~])*"

    def word_pattern(word):
        return gap.join(re.escape(bytes([byte])) for byte in word)

    return re.compile(sep.join(word_pattern(word) for word in text.split(b" ")))


def read_until_pattern(master, pattern, timeout_s=None, initial=b""):
    """Read until the regex ``pattern`` matches the bytes seen so far.

    ``initial`` carries the tail already seen by an earlier wait
    into the match, so a needle split across the two reads still
    matches; only the newly read bytes are returned. The bound
    scales with the measured load average like `read_until`.
    """
    timeout_s = shipgate.smoke_timeout(20.0 if timeout_s is None else timeout_s)
    seen = b""
    window = bytes(initial)
    deadline = time.monotonic() + timeout_s
    while not pattern.search(window):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(
                f"timed out waiting for {pattern.pattern!r}; saw {window[-200:]!r}"
            )
        ready, _, _ = select.select([master], [], [], remaining)
        if not ready:
            raise AssertionError(
                f"timed out waiting for {pattern.pattern!r}; saw {window[-200:]!r}"
            )
        try:
            chunk = os.read(master, 65536)
        except OSError:
            raise AssertionError(f"pty closed before {pattern.pattern!r}; saw {window[-200:]!r}")
        if not chunk:
            raise AssertionError(f"pty EOF before {pattern.pattern!r}; saw {window[-200:]!r}")
        seen += chunk
        window += chunk
    return seen


def _emulate_token():
    """Split a pty capture into text runs and escape sequences."""
    return re.compile(
        r"(?P<text>[^\x1b]+)"
        r"|\x1b\](?P<osc>[^\x07\x1b]*)(?:\x07|\x1b\\)"
        r"|\x1b\[(?P<csi>[0-9;?]*)(?P<final>[ -/]*[@-~])"
        r"|\x1b(?P<esc>.)"
    )


def emulate_screen(stream, rows=24, cols=80):
    """Replay a capture into a cell grid, as the user sees it.

    The diff painter repaints only changed cells with absolute
    cursor moves, so a sentence never arrives as one contiguous
    byte run: a cell that already shows the letter is skipped.
    Matching the raw bytes then misses text the screen plainly
    shows, while the emulator keeps every skipped cell's letter
    and reads back exactly the visible line. Only cursor motion
    and erasure shape the grid; style, OSC and mode sequences are
    ignored, and every cell holds one character.
    """
    grid = [[" "] * cols for _ in range(rows)]
    row, col = 0, 0

    def put(char):
        nonlocal row, col
        if char in ("\r", "\n"):
            if char == "\n":
                row = min(rows - 1, row + 1)
            col = 0
            return
        if col >= cols:
            row = min(rows - 1, row + 1)
            col = 0
        grid[row][col] = char
        col += 1

    for match in _emulate_token().finditer(stream):
        text = match.group("text")
        if text is not None:
            for char in text:
                if char != "\x07":
                    put(char)
            continue
        if match.group("csi") is None:
            continue
        numbers = [int(n) for n in match.group("csi").split(";") if n.isdigit()]
        final = match.group("final")
        if final in ("H", "f"):
            row = min(rows - 1, max(0, (numbers[0] if numbers else 1) - 1))
            col = min(cols, max(0, (numbers[1] if len(numbers) > 1 else 1) - 1))
        elif final == "A":
            row = max(0, row - (numbers[0] if numbers else 1))
        elif final in ("B", "e"):
            row = min(rows - 1, row + (numbers[0] if numbers else 1))
        elif final == "C":
            col = min(cols, col + (numbers[0] if numbers else 1))
        elif final == "D":
            col = max(0, col - (numbers[0] if numbers else 1))
        elif final == "G":
            col = min(cols, max(0, (numbers[0] if numbers else 1) - 1))
        elif final == "K":
            mode = numbers[0] if numbers else 0
            if mode in (0, 2):
                for i in range(col, cols):
                    grid[row][i] = " "
            if mode in (1, 2):
                for i in range(col):
                    grid[row][i] = " "
        elif final == "J" and numbers[:1] == [2]:
            grid = [[" "] * cols for _ in range(rows)]
    return ["".join(line) for line in grid]


def read_count(path):
    """The number of lines in `path`, or 0 when it is not there yet.

    The fake direct read appends one line per recorded invocation,
    so the refetch case polls this instead of sleeping through the
    poll.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            return len(handle.read().splitlines())
    except FileNotFoundError:
        return 0


def read_until_closed(master, needle, timeout_s=None):
    """Collect teardown bytes until ``needle`` arrives or the pty closes.

    Like ``read_until``, but the child exiting first is an ending,
    not a failure: the smoke tests call this after ``proc.wait`` to
    gather the teardown bytes (leaving the alternate screen) that may
    already be fully written when the child is gone. A missing needle
    still fails the caller's ``assertIn``, so nothing passes silent.
    The bound scales with the measured load average like
    `read_until`.
    """
    timeout_s = shipgate.smoke_timeout(20.0 if timeout_s is None else timeout_s)
    seen = b""
    deadline = time.monotonic() + timeout_s
    while needle not in seen:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([master], [], [], remaining)
        if not ready:
            break
        try:
            chunk = os.read(master, 65536)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
    return seen


class ReadUntilInitial(unittest.TestCase):
    """The ``initial`` tail threads an earlier wait into the next match."""

    def _pipe_with(self, chunk):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.write(write_fd, chunk)
        return read_fd

    def test_read_until_matches_across_the_boundary(self):
        master = self._pipe_with(b"\x1b[7m")
        seen = read_until(master, b"\x1b[9;1H\x1b[7m", timeout_s=5.0, initial=b"\x1b[9;1H")
        self.assertEqual(seen, b"\x1b[7m")

    def test_read_until_pattern_matches_across_the_boundary(self):
        master = self._pipe_with(b"need you")
        seen = read_until_pattern(
            master,
            gap_pattern(b"7 things need you"),
            timeout_s=5.0,
            initial=b"7 things ",
        )
        self.assertEqual(seen, b"need you")

    def test_read_until_timeout_reports_the_carried_tail(self):
        with self.assertRaises(AssertionError) as ctx:
            read_until(
                self._pipe_with(b""),
                b"needle-that-never-arrives",
                timeout_s=0.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_eof_reports_the_carried_tail(self):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        self.addCleanup(os.close, read_fd)
        with self.assertRaises(AssertionError) as ctx:
            read_until(
                read_fd,
                b"needle-that-never-arrives",
                timeout_s=5.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_select_timeout_reports_the_carried_tail(self):
        # An empty pipe with the write end held open never reads
        # ready, so a positive budget reaches the `not ready` branch
        # instead of the expired-deadline branch above.
        with self.assertRaises(AssertionError) as ctx:
            read_until(
                self._pipe_with(b""),
                b"needle-that-never-arrives",
                timeout_s=0.2,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_pty_closed_reports_the_carried_tail(self):
        # A pty master whose slave is already closed selects ready
        # but raises EIO on read: the real torn-down-pane path.
        master, slave = pty.openpty()
        os.close(slave)
        self.addCleanup(os.close, master)
        with self.assertRaises(AssertionError) as ctx:
            read_until(
                master,
                b"needle-that-never-arrives",
                timeout_s=5.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("pty closed", str(ctx.exception))
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_pattern_timeout_reports_the_carried_tail(self):
        with self.assertRaises(AssertionError) as ctx:
            read_until_pattern(
                self._pipe_with(b""),
                re.compile(b"needle-that-never-arrives"),
                timeout_s=0.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_pattern_eof_reports_the_carried_tail(self):
        read_fd, write_fd = os.pipe()
        os.close(write_fd)
        self.addCleanup(os.close, read_fd)
        with self.assertRaises(AssertionError) as ctx:
            read_until_pattern(
                read_fd,
                re.compile(b"needle-that-never-arrives"),
                timeout_s=5.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_pattern_select_timeout_reports_the_carried_tail(self):
        # Same never-ready pipe as above, for the pattern matcher.
        with self.assertRaises(AssertionError) as ctx:
            read_until_pattern(
                self._pipe_with(b""),
                re.compile(b"needle-that-never-arrives"),
                timeout_s=0.2,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("carried-tail-marker", str(ctx.exception))

    def test_read_until_pattern_pty_closed_reports_the_carried_tail(self):
        # Same torn-down pty as above, for the pattern matcher.
        master, slave = pty.openpty()
        os.close(slave)
        self.addCleanup(os.close, master)
        with self.assertRaises(AssertionError) as ctx:
            read_until_pattern(
                master,
                re.compile(b"needle-that-never-arrives"),
                timeout_s=5.0,
                initial=b"earlier-bytes-carried-tail-marker",
            )
        self.assertIn("pty closed", str(ctx.exception))
        self.assertIn("carried-tail-marker", str(ctx.exception))


class ScaledWaits(unittest.TestCase):
    """The pane-wait bounds scale with the measured load average.

    Needs no binary: the helpers route their bound through
    `shipgate.smoke_timeout`, so a loaded host waits longer instead
    of timing out on slow panes. The cases below prove the routing
    with instant needles, never with timing.
    """

    def _pipe_with(self, chunk):
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.write(write_fd, chunk)
        return read_fd

    def test_read_until_scales_its_default_bound(self):
        seen = []
        real = shipgate.smoke_timeout

        def fake(base):
            seen.append(base)
            return real(base, load1_fn=lambda: 0.0, cpus_fn=lambda: 4)

        with mock.patch.object(shipgate, "smoke_timeout", fake):
            read_until(self._pipe_with(b"needle-here"), b"needle-here")
        self.assertEqual(seen, [20.0])

    def test_read_until_scales_an_explicit_bound(self):
        seen = []
        real = shipgate.smoke_timeout

        def fake(base):
            seen.append(base)
            return real(base, load1_fn=lambda: 0.0, cpus_fn=lambda: 4)

        with mock.patch.object(shipgate, "smoke_timeout", fake):
            read_until(self._pipe_with(b"needle-here"), b"needle-here", timeout_s=7.0)
        self.assertEqual(seen, [7.0])

    def test_the_snapshot_stub_serves_the_fixture(self):
        scratch = tempfile.mkdtemp(prefix="korapy-smoke-stub-")
        self.addCleanup(shutil.rmtree, scratch, True)
        stub = write_snapshot_stub(scratch)
        proc = subprocess.run(
            [stub, "snapshot", "--json"], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 0)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["schema_version"], json.loads(FIXTURE.read_bytes())["schema_version"])
        self.assertIn("agents", doc)

    def test_the_snapshot_stub_records_other_invocations(self):
        scratch = tempfile.mkdtemp(prefix="korapy-smoke-stub-")
        self.addCleanup(shutil.rmtree, scratch, True)
        stub = write_snapshot_stub(scratch)
        argv_log = os.path.join(scratch, "argv.log")
        env = dict(os.environ, KORAPY_ARGV_LOG=argv_log)
        proc = subprocess.run(
            [stub, "answer", "repo-a#38", "1"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )
        self.assertEqual(proc.returncode, 0)
        with open(argv_log, encoding="utf-8") as handle:
            self.assertEqual(handle.read().split(), ["answer", "repo-a#38", "1"])

    def test_read_until_pattern_scales_its_default_bound(self):
        seen = []
        real = shipgate.smoke_timeout

        def fake(base):
            seen.append(base)
            return real(base, load1_fn=lambda: 0.0, cpus_fn=lambda: 4)

        with mock.patch.object(shipgate, "smoke_timeout", fake):
            read_until_pattern(self._pipe_with(b"needle-here"), re.compile(b"needle"))
        self.assertEqual(seen, [20.0])

    def test_read_until_redrawn_digit_scales_only_once(self):
        # The digit wait threads its bound through `read_until`,
        # which scales it: entering `smoke_timeout` here too would
        # scale the already-scaled bound a second time. A loaded
        # host (factor 4) makes the double entry visible.
        seen = []
        real = shipgate.smoke_timeout

        def fake(base):
            seen.append(base)
            return real(base, load1_fn=lambda: 16.0, cpus_fn=lambda: 4)

        with mock.patch.object(shipgate, "smoke_timeout", fake):
            read_until_redrawn_digit(self._pipe_with(b"m4\x1b["), 4)
        self.assertEqual(seen, [20.0])


#: The fake `korapy` every smoke case runs with: the binary reads
#: its fleet through a direct `korapy snapshot --json` subprocess
#: (never only the HTTP stub), so without a fake on PATH it would
#: read the host's real fleet. `__FIXTURE__` is replaced with the
#: `repr` of the fixture path when a case writes the stub. The fake
#: fails fast while the stub port is unreachable, so the backoff
#: case keeps counting down instead of parking on the startup
#: waiting line. `KORAPY_SMOKE_STUB_PORT` names the stub; unset reads
#: as always up. `KORAPY_SMOKE_DIRECT_DELAY_S` holds the direct read
#: open that many seconds first, modelling a slow host read for the
#: cases that prove the loop stays live while it pends.
FAKE_KORAPY = """#!/usr/bin/env python3
import json
import os
import socket
import sys
import time

fixture = __FIXTURE__
argv = sys.argv[1:]
if argv[:1] == ["snapshot"]:
    port = os.environ.get("KORAPY_SMOKE_STUB_PORT")
    if port:
        # Fail fast while the stub is unreachable: the backoff case
        # launches against a dead port, and the direct error carries
        # the retry countdown the header counts down. A fake that
        # waited it out would park the startup on the waiting line
        # instead of the countdown that case proves.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(("127.0.0.1", int(port)))
        except (OSError, ValueError):
            sys.exit(1)
        finally:
            probe.close()
    delay = os.environ.get("KORAPY_SMOKE_DIRECT_DELAY_S")
    if delay:
        try:
            time.sleep(float(delay))
        except ValueError:
            pass
    reads = os.environ.get("KORAPY_SNAPSHOT_LOG")
    if reads:
        with open(reads, "a", encoding="utf-8") as handle:
            handle.write("snapshot --json\\n")
    with open(fixture, encoding="utf-8") as handle:
        doc = json.load(handle)
    header = doc.get("fleet_header")
    if isinstance(header, dict):
        header["now"] = time.time()
    json.dump(doc, sys.stdout)
    sys.exit(0)
log = os.environ.get("KORAPY_ARGV_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(argv) + "\\n")
sys.exit(0)
"""


def write_snapshot_stub(directory):
    """Write the fake `korapy` snapshot stub into `directory`.

    Returns the stub path. The stub serves the committed fixture
    (with a fresh `now`, like the HTTP stub) for the direct
    `snapshot` read and records any other invocation to
    `KORAPY_ARGV_LOG` when set, so the answer-posting case keeps its
    argv contract through the same fake.
    """
    stub = os.path.join(directory, "korapy")
    with open(stub, "w", encoding="utf-8") as handle:
        handle.write(FAKE_KORAPY.replace("__FIXTURE__", repr(str(FIXTURE))))
    os.chmod(stub, os.stat(stub).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return stub


@unittest.skipUnless(
    BINARY.is_file(), f"{BINARY} missing: run `make tui` first, smoke test skipped"
)
class TuiSmoke(unittest.TestCase):
    def setUp(self):
        # A stale binary tests yesterday's code: refuse it up front
        # instead of failing cases one by one. The module skip above
        # already covers a missing binary.
        fresh, reason = binary_freshness(BINARY, _tui_sources())
        if not fresh:
            self.fail(f"stale smoke binary: {reason}")
        # The binary reaches the real fleet through a direct
        # `korapy snapshot --json` subprocess unless a fake shadows
        # it, and its drafts read `KORAPY_STATE`: every case runs
        # with the fake first on PATH and a scratch state dir, so
        # the cases never touch the host's real fleet, no matter how
        # many tickets it holds. Both are restored afterwards, so
        # the runner's own environment never leaks into other suites.
        scratch = tempfile.mkdtemp(prefix="korapy-smoke-env-")
        self.addCleanup(shutil.rmtree, scratch, True)
        write_snapshot_stub(scratch)
        state = os.path.join(scratch, "state")
        os.makedirs(state)
        self._saved_path = os.environ.get("PATH", "")
        self._saved_state = os.environ.get("KORAPY_STATE")
        os.environ["PATH"] = scratch + os.pathsep + self._saved_path
        os.environ["KORAPY_STATE"] = state
        self.addCleanup(self._restore_smoke_env)

    def _restore_smoke_env(self):
        os.environ["PATH"] = self._saved_path
        if self._saved_state is None:
            os.environ.pop("KORAPY_STATE", None)
        else:
            os.environ["KORAPY_STATE"] = self._saved_state

    def _stub_port(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        server.daemon_threads = True
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_address[1]

    def _spawn_tui(self, port, poll_s=None, extra_env=None, extra_argv=(), direct_delay_s=None):
        """Spawn the binary on an 80x24 pty against the stub server.

        ``KORAPY_SMOKE_STUB_PORT`` always names the stub, so the
        fake direct read fails fast while the stub is unreachable
        (dead port, stopped server) and the backoff case counts the
        retry countdown instead of instant fixture data.
        ``direct_delay_s`` holds the fake direct read open, modelling
        a slow host read for the cases that prove the loop stays
        live while it pends. The outside-tmux route is pinned here,
        so any inherited ``TMUX`` (from a suite run inside tmux) is
        dropped: the tmux route has its own private-server case
        below. ``extra_env`` overrides the environment per case (a
        ``None`` value scrubs the key): the query cases pass
        ``COLORTERM=truecolor`` with ``NO_COLOR`` and ``COLORFGBG``
        scrubbed so the suite's own terminal never leaks into the
        detection. The query budget knob is scrubbed too, so
        an exported ``KORAPY_TUI_QUERY_TIMEOUT_MS`` never leaks into
        a case asserting the default budget. ``extra_argv``
        appends flags such as ``--poll-s``.
        """
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.addCleanup(os.close, master)
        env = dict(os.environ, TERM="xterm-256color")
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env.pop("KORAPY_TUI_QUERY_TIMEOUT_MS", None)
        env["KORAPY_SMOKE_STUB_PORT"] = str(port)
        if direct_delay_s is not None:
            env["KORAPY_SMOKE_DIRECT_DELAY_S"] = str(direct_delay_s)
        if extra_env:
            for key, value in extra_env.items():
                if value is None:
                    env.pop(key, None)
                else:
                    env[key] = value
        argv = [str(BINARY), "--addr", f"127.0.0.1:{port}", *extra_argv]
        if poll_s is not None:
            argv += ["--poll-s", str(poll_s)]
        try:
            proc = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        self.addCleanup(proc.kill)
        return proc, master

    def _drain(self, master, seen):
        """Read the pty until it goes idle, returning all bytes seen."""
        time.sleep(0.2)
        while True:
            ready, _, _ = select.select([master], [], [], 0.2)
            if not ready:
                break
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            seen += chunk
        return seen

    def test_q_quits_from_a_real_terminal(self):
        port = self._stub_port()
        proc, master = self._spawn_tui(port)

        try:
            seen = read_until(master, ENTER_ALTERNATE)
            for key in (b"j", b"p", b"q"):
                os.write(master, key)
                time.sleep(0.5)
            code = proc.wait(timeout=10)
            seen = self._drain(master, seen)
        finally:
            try:
                proc.kill()
            except OSError:
                pass

        self.assertEqual(code, 0, "q quits with exit 0 without needing Enter")
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")
        self.assertIn(SHOW_CURSOR, seen, "exit shows the cursor again")
        lflag = termios.tcgetattr(master)[3]
        self.assertTrue(
            lflag & termios.ECHO and lflag & termios.ICANON,
            "raw mode is off after exit: echo and canonical mode are back",
        )

    def test_a_opens_the_agents_table_and_q_returns_home(self):
        """`a` opens the Agents screen; `q` goes back Home, `q` quits.

        From Home, one ``a`` swaps the panes for the ruled agents
        table (the TICKET head, the per-role counts, the sort key on
        the hint bar); ``q`` returns Home instead of quitting, and
        the second ``q`` quits 0 with the terminal restored.
        """
        port = self._stub_port()
        proc, master = self._spawn_tui(port)
        try:
            read_until(master, ENTER_ALTERNATE)
            read_until(master, b"data as of", timeout_s=30)
            seen = self._drain(master, b"")
            os.write(master, b"a")
            seen = read_until(master, b"TICKET", timeout_s=10)
            seen = self._drain(master, seen)
            self.assertIn(
                b"3 of 6 slots",
                seen,
                "the counts line names the server slot accounting",
            )
            # The renderer diffs frames and repaints only changed
            # cells, so the header's last count can arrive in its own
            # cursor-addressed write; the gap pattern pins the words
            # with escapes between the bytes, as elsewhere in this file.
            self.assertRegex(
                seen,
                gap_pattern(b"proj-a 1, proj-b 1"),
                "the counts line names the per-project counts",
            )
            self.assertIn(
                b"s/S sort",
                seen,
                "the agents hint bar names the sort key",
            )
            os.write(master, b"q")
            seen = read_until(master, b"Running now", timeout_s=10)
            os.write(master, b"q")
            code = proc.wait(timeout=10)
            seen = self._drain(master, seen)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q quits from Home after leaving Agents")
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")

    def test_enter_on_a_decision_shows_the_ticket_and_y_copies_its_url(self):
        """Enter on a Decision opens its popup; y copies its URL.

        Needs you opens with the decision row selected, so one Enter
        shows the modal popup with the ticket ref, its ticket URL
        above the dashboard URL; ``1`` picks the first option (the
        confirm line shows), a later ``Enter`` sends through the
        case fake ``korapy``, which records its argv and toasts the
        posted result; ``y`` then emits the OSC 52 copy of the ticket
        URL, and Esc steps back with ``q`` closing the popup and a
        second ``q`` quitting cleanly from Home.
        """
        import base64

        port = self._stub_port()
        ticket_url = b"https://example.com/repo-a/38"
        dashboard_url = f"http://127.0.0.1:{port}/#/t/repo-a/38".encode()
        scratch = tempfile.mkdtemp(prefix="korapy-smoke-answer-")
        self.addCleanup(shutil.rmtree, scratch, True)
        argv_log = os.path.join(scratch, "argv.log")
        env = {
            "PATH": scratch + os.pathsep + os.environ.get("PATH", ""),
            "KORAPY_ARGV_LOG": argv_log,
            "KORAPY_STATE": os.path.join(scratch, "state"),
        }
        proc, master = self._spawn_tui(port, extra_env=env)
        try:
            seen = read_until(master, ENTER_ALTERNATE)
            if b"data as of" not in seen:
                read_until(master, b"data as of", timeout_s=30)
            os.write(master, b"\r")
            # The popup is an overlay: the diff painter repaints
            # only changed cells, so a fresh popup can reach the
            # screen split anywhere with cursor moves between the
            # bytes (even a reused Home cell going missing). A
            # SIGWINCH size bounce forces one full repaint, after
            # which the popup lines arrive contiguous.
            time.sleep(1.0)
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 81, 0, 0))
            seen = read_until(master, b"Ticket URL: ", timeout_s=10)
            seen = self._drain(master, seen)
            self.assertIn(
                b"Ticket URL: " + ticket_url,
                seen,
                "the popup shows the server-sent ticket URL",
            )
            # The long URL can paint split across cells (the diff
            # painter skips unchanged cells), so match the drained
            # bytes with the gap-tolerant needle instead of a
            # contiguous literal.
            seen = self._drain(master, seen)
            self.assertRegex(
                seen,
                gap_pattern(b"Dashboard: " + dashboard_url),
                "the popup shows the dashboard URL under the polled address",
            )
            # Pick the first option: the confirm line shows under
            # the rows. The send waits out the 250 ms pick window,
            # so the refresh below lands after it.
            os.write(master, b"1")
            time.sleep(0.6)
            os.write(master, b"\r")
            # The fresh toast paints over the popup with the same
            # diff reuse, so bounce back to 80 columns for one full
            # repaint while the 2 s toast is still alive.
            time.sleep(0.3)
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            # The bounce repaint can split the toast word by word
            # (the diff painter skips unchanged cells), so the needle
            # tolerates gaps like the help text below.
            seen = read_until_pattern(
                master, gap_pattern(b"answered repo-a#38 with option 1"), timeout_s=10
            )
            seen = self._drain(master, seen)
            self.assertRegex(
                seen,
                gap_pattern(b"answered repo-a#38 with option 1"),
                "Enter sends through korapy answer and toasts the posted result",
            )
            with open(argv_log, encoding="utf-8") as handle:
                recorded = handle.read().split()
            self.assertEqual(
                recorded,
                ["answer", "repo-a#38", "1"],
                "the stub korapy records argv only, never a shell string",
            )
            os.write(master, b"y")
            seen = read_until(master, b"\x1b]52;c;", timeout_s=10)
            payload = base64.b64encode(ticket_url)
            self.assertIn(
                payload,
                seen,
                "yank copies the ticket URL through OSC 52",
            )
            os.write(master, b"\x1b")
            time.sleep(0.5)
            os.write(master, b"q")
            time.sleep(0.5)
            os.write(master, b"q")
            code = proc.wait(timeout=10)
            seen = self._drain(master, seen)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q quits from Home after q closed the popup")
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")

    def test_enter_on_an_agent_row_opens_the_merged_popup(self):
        """Enter on a needs-you item with an agent row merges both.

        The binary runs in a pane of a real private tmux server so
        the popup reads as screen text: ``j`` moves to the lost
        agent, ``Enter`` opens one popup with the agent facts and
        the ticket URL, a second ``Enter`` opens the full agent
        view, and ``Esc`` then ``q`` leave cleanly. Skipped with a
        message when tmux is not installed.
        """
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed: tmux popup test skipped")
        port = self._stub_port()
        socket_name = f"korapy-tui-test-popup-{os.getpid()}"
        tmux = ["tmux", "-L", socket_name, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)

        def tmux_run(*argv):
            return subprocess.run(tmux + list(argv), capture_output=True, text=True, timeout=30)

        new = tmux_run(
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-s",
            "popup",
            "--",
            str(BINARY),
            "--addr",
            f"127.0.0.1:{port}",
        )
        self.assertEqual(new.returncode, 0, f"the private server starts: {new.stderr}")

        def pane_text():
            return tmux_run("capture-pane", "-p", "-t", "popup").stdout

        def wait_for(needle, timeout_s):
            # The tmux cases poll the pane itself; the deadline only
            # scales with the measured load average, so a loaded host
            # waits longer instead of timing out on slow panes.
            timeout_s = shipgate.smoke_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            while True:
                seen = pane_text()
                if needle in seen:
                    return seen
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for {needle!r}; pane showed {seen[-500:]!r}")
                time.sleep(0.3)

        wait_for("data as of", timeout_s=30)
        tmux_run("send-keys", "-t", "popup", "j")
        tmux_run("send-keys", "-t", "popup", "Enter")
        # Agent popups open on the Summary tab; Tab reaches Log.
        seen = wait_for("Agent: agent-a9", timeout_s=15)
        tmux_run("send-keys", "-t", "popup", "Tab")
        # The stub answers no timeline, so the Log tab reads the
        # snapshot ladder with the older-data note.
        seen = wait_for("Taken by a worker", timeout_s=15)
        self.assertIn("older data", seen)
        tmux_run("send-keys", "-t", "popup", "Tab")
        tmux_run("send-keys", "-t", "popup", "Tab")
        seen = wait_for("Agent: agent-a9", timeout_s=15)
        self.assertIn(
            "Ticket URL: https://example.com/repo-a/41",
            seen,
            "the merged popup pins the ticket URL",
        )
        # Enter in the popup opens the full agent view, whose bar
        # names no Enter; Esc closes the view back to Home.
        tmux_run("send-keys", "-t", "popup", "Enter")
        time.sleep(1.0)
        seen = pane_text()
        self.assertNotIn(
            "Enter choose",
            seen,
            "Enter leaves the popup for the agent view",
        )
        tmux_run("send-keys", "-t", "popup", "Escape")
        time.sleep(0.5)
        seen = pane_text()
        self.assertIn("data as of", seen, "Esc closes the agent view to Home")
        self.assertNotIn(
            "Enter choose",
            seen,
            "no popup box reads after Esc",
        )

    def test_plain_log_prints_the_ladder_and_falls_back(self):
        """`--plain log <ref>` prints the ladder without a box.

        Against the plain stub (no `/v1/timeline` route) the
        print falls back to the snapshot ladder with the
        older-data note, exit 0; a bad ref exits 4 and an
        unknown ticket exits 1.
        """
        port = self._stub_port()

        def plain(*argv):
            return subprocess.run(
                [str(BINARY), "--addr", f"127.0.0.1:{port}", *argv],
                capture_output=True,
                text=True,
                timeout=30,
            )

        run = plain("--plain", "log", "repo-a#42")
        self.assertEqual(run.returncode, 0, f"plain log exits 0: {run.stderr}")
        self.assertIn("Review the dashboard patch (repo-a#42)", run.stdout)
        self.assertIn("STATE", run.stdout)
        self.assertIn("Taken by a worker", run.stdout)
        self.assertIn("older data", run.stdout)
        self.assertNotIn("\x1b", run.stdout, "a piped print carries no escapes")
        self.assertNotIn("claim", run.stdout.lower())
        ascii = plain("--plain", "--ascii", "log", "repo-a#42")
        self.assertEqual(ascii.returncode, 0, f"ascii plain log exits 0: {ascii.stderr}")
        self.assertNotIn("\x1b", ascii.stdout, "ascii piped carries no escapes")
        self.assertNotIn("claim", ascii.stdout.lower())
        bad = plain("--plain", "log", "repo-a")
        self.assertEqual(bad.returncode, 4)
        missing = plain("--plain", "log", "repo-a#404")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no log yet", missing.stdout)

    def test_plain_log_maps_the_timeline_steps_and_events(self):
        """A served timeline answers the Log print with its steps.

        The stub serves one canned timeline document: the print
        maps its steps (with the fix-round sub-rows), folds the
        repeats in the recent events, hides the unrequired UI
        review step, and names no older data.
        """
        doc = {
            "schema": 1,
            "ref": "repo-a#42",
            "title": "Review the dashboard patch",
            "as_of": time.time(),
            "steps": [
                {"key": "filed", "state": "done", "detail": "open"},
                {"key": "ready", "state": "done", "detail": "no wait"},
                {
                    "key": "taken",
                    "state": "done",
                    "detail": "claimed by worker 1",
                },
                {
                    "key": "worker",
                    "state": "now",
                    "detail": "worker 1 running",
                },
                {
                    "key": "pull",
                    "state": "done",
                    "detail": "pull 91 open",
                },
                {
                    "key": "review",
                    "state": "now",
                    "detail": "waiting for review",
                },
                {"key": "fixes", "state": "now", "detail": "2 rounds"},
                {
                    "key": "fixes",
                    "state": "failed",
                    "detail": "round 1 of 2: 3 findings",
                },
                {
                    "key": "ui_review",
                    "state": "na",
                    "detail": "not required",
                },
                {
                    "key": "checks",
                    "state": "waiting",
                    "detail": "not read yet",
                },
                {"key": "merged", "state": "waiting", "detail": "open"},
                {"key": "closed", "state": "waiting", "detail": "open"},
            ],
            "events": [
                {
                    "at": time.time(),
                    "kind": "wait",
                    "text": "day cap reached",
                    "count": 3,
                },
            ],
            "truncated": False,
        }

        class TimelineStubHandler(StubHandler):
            timeline_body = json.dumps(doc).encode()

            def do_GET(self):  # noqa: A002 - stdlib override keeps the name
                if self.path.startswith("/v1/timeline"):
                    self._send_json(self.timeline_body)
                else:
                    super().do_GET()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TimelineStubHandler)
        server.daemon_threads = True
        runner = threading.Thread(target=server.serve_forever, daemon=True)
        runner.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]
        run = subprocess.run(
            [str(BINARY), "--addr", f"127.0.0.1:{port}", "--plain", "log", "repo-a#42"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(run.returncode, 0, f"plain log exits 0: {run.stderr}")
        self.assertIn("round 1 of 2", run.stdout)
        self.assertIn("Recent events", run.stdout)
        self.assertIn("day cap reached x3", run.stdout)
        self.assertNotIn("UI review", run.stdout)
        self.assertNotIn("older data", run.stdout)
        self.assertNotIn("claim", run.stdout.lower())
        # A ticket outside the snapshot still prints while the
        # timeline answers: exit 0 with unknown project and round,
        # never `no log yet`.
        outside = subprocess.run(
            [str(BINARY), "--addr", f"127.0.0.1:{port}", "--plain", "log", "other#7"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(outside.returncode, 0, f"plain log exits 0: {outside.stderr}")
        self.assertIn("project ?", outside.stdout)
        self.assertIn("round ?", outside.stdout)
        self.assertIn("Taken by a worker", outside.stdout)
        self.assertNotIn("no log yet", outside.stdout)
        self.assertNotIn("claim", outside.stdout.lower())
        self.assertNotIn("\x1b", run.stdout, "a piped print carries no escapes")

    def test_enter_on_a_stuck_item_shows_why_and_do(self):
        """Enter on a Stuck item opens its popup with why and do.

        The binary runs in a pane of a real private tmux server so
        the popup reads as screen text: three ``j`` presses reach
        the stuck row, ``Enter`` opens one popup with the stuck ref,
        its why and do lines and the ticket URL, and ``q`` closes
        it. Skipped with a message when tmux is not installed.
        """
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed: stuck popup test skipped")
        port = self._stub_port()
        socket_name = f"korapy-tui-test-stuck-{os.getpid()}"
        tmux = ["tmux", "-L", socket_name, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)

        def tmux_run(*argv):
            return subprocess.run(tmux + list(argv), capture_output=True, text=True, timeout=30)

        new = tmux_run(
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-s",
            "stuck",
            "--",
            str(BINARY),
            "--addr",
            f"127.0.0.1:{port}",
        )
        self.assertEqual(new.returncode, 0, f"the private server starts: {new.stderr}")

        def pane_text():
            return tmux_run("capture-pane", "-p", "-t", "stuck").stdout

        def wait_for(needle, timeout_s):
            # The tmux cases poll the pane itself; the deadline only
            # scales with the measured load average, so a loaded host
            # waits longer instead of timing out on slow panes.
            timeout_s = shipgate.smoke_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            while True:
                seen = pane_text()
                if needle in seen:
                    return seen
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for {needle!r}; pane showed {seen[-500:]!r}")
                time.sleep(0.3)

        wait_for("data as of", timeout_s=30)
        for _ in range(3):
            tmux_run("send-keys", "-t", "stuck", "j")
            time.sleep(0.3)
        tmux_run("send-keys", "-t", "stuck", "Enter")
        # Task popups open on the Log tab; two Tabs round to Summary.
        tmux_run("send-keys", "-t", "stuck", "Tab")
        time.sleep(0.3)
        tmux_run("send-keys", "-t", "stuck", "Tab")
        # The pinned ticket URL only reads on Summary, so it proves
        # the tab round landed.
        seen = wait_for("Ticket URL: https://example.com/repo-a/44", timeout_s=15)
        self.assertIn(
            "Stuck repo-a#44",
            seen,
            "the stuck popup names its ticket",
        )
        self.assertIn(
            "Why:",
            seen,
            "the stuck popup labels its cause",
        )
        self.assertIn(
            "Do:",
            seen,
            "the stuck popup labels its next step",
        )
        self.assertIn(
            "Ticket URL: https://example.com/repo-a/44",
            seen,
            "the stuck popup pins the ticket URL",
        )
        tmux_run("send-keys", "-t", "stuck", "q")
        time.sleep(0.5)
        seen = pane_text()
        self.assertNotIn(
            "Enter choose",
            seen,
            "q closes the stuck popup",
        )

    def test_enter_on_a_doctor_item_shows_the_generic_popup(self):
        """Enter on a doctor item opens the generic popup.

        The binary runs in a pane of a real private tmux server so
        the popup reads as screen text: six ``j`` presses reach the
        doctor row, ``Enter`` opens one popup with the doctor ref
        and its why line, and ``q`` closes it. Skipped with a
        message when tmux is not installed.
        """
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed: doctor popup test skipped")
        port = self._stub_port()
        socket_name = f"korapy-tui-test-doctor-{os.getpid()}"
        tmux = ["tmux", "-L", socket_name, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)

        def tmux_run(*argv):
            return subprocess.run(tmux + list(argv), capture_output=True, text=True, timeout=30)

        new = tmux_run(
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-s",
            "doctor",
            "--",
            str(BINARY),
            "--addr",
            f"127.0.0.1:{port}",
        )
        self.assertEqual(new.returncode, 0, f"the private server starts: {new.stderr}")

        def pane_text():
            return tmux_run("capture-pane", "-p", "-t", "doctor").stdout

        def wait_for(needle, timeout_s):
            # The tmux cases poll the pane itself; the deadline only
            # scales with the measured load average, so a loaded host
            # waits longer instead of timing out on slow panes.
            timeout_s = shipgate.smoke_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            while True:
                seen = pane_text()
                if needle in seen:
                    return seen
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for {needle!r}; pane showed {seen[-500:]!r}")
                time.sleep(0.3)

        wait_for("data as of", timeout_s=30)
        for _ in range(6):
            tmux_run("send-keys", "-t", "doctor", "j")
            time.sleep(0.3)
        tmux_run("send-keys", "-t", "doctor", "Enter")
        # Generic popups open on the Log tab; two Tabs round to Summary.
        tmux_run("send-keys", "-t", "doctor", "Tab")
        time.sleep(0.3)
        tmux_run("send-keys", "-t", "doctor", "Tab")
        # The pinned dashboard URL only reads on Summary, so it
        # proves the tab round landed.
        seen = wait_for("Dashboard: http://127.0.0.1:", timeout_s=15)
        self.assertIn(
            "Doctor deps:example-tool",
            seen,
            "the generic popup names its ticket",
        )
        self.assertIn(
            "Why:",
            seen,
            "the generic popup labels its cause",
        )
        self.assertIn(
            "example-tool is not installed",
            seen,
            "the generic popup shows the full why line",
        )
        tmux_run("send-keys", "-t", "doctor", "q")
        time.sleep(0.5)
        seen = pane_text()
        self.assertNotIn(
            "Enter choose",
            seen,
            "q closes the generic popup",
        )

    def test_y_inside_tmux_routes_through_load_buffer(self):
        """y inside tmux copies through ``tmux load-buffer -w -``.

        The binary runs in a pane of a real private tmux server
        (scratch socket, empty config, ``set-clipboard external``;
        the session is created before ``window-size manual``).
        Pressing ``y`` on a Decision lands the ticket URL in
        ``tmux show-buffer`` and flashes a `copied ticket URL`
        toast. Skipped with a message when tmux is not
        installed.
        """
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed: tmux copy test skipped")
        port = self._stub_port()
        ticket_url = "https://example.com/repo-a/38"
        socket_name = f"korapy-tui-test-{os.getpid()}"
        tmux = ["tmux", "-L", socket_name, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)

        def tmux_run(*argv):
            return subprocess.run(tmux + list(argv), capture_output=True, text=True, timeout=30)

        new = tmux_run(
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-s",
            "copy",
            "--",
            str(BINARY),
            "--addr",
            f"127.0.0.1:{port}",
        )
        self.assertEqual(new.returncode, 0, f"the private server starts: {new.stderr}")
        self.assertEqual(
            tmux_run("set-option", "-g", "set-clipboard", "external").returncode,
            0,
            "the private server takes set-clipboard external",
        )
        self.assertEqual(
            tmux_run("set-option", "-g", "window-size", "manual").returncode,
            0,
            "the private server takes window-size manual",
        )

        def pane_text():
            return tmux_run("capture-pane", "-p", "-t", "copy").stdout

        def wait_for(needle, timeout_s):
            # The tmux cases poll the pane itself; the deadline only
            # scales with the measured load average, so a loaded host
            # waits longer instead of timing out on slow panes.
            timeout_s = shipgate.smoke_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            while True:
                seen = pane_text()
                if needle in seen:
                    return seen
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for {needle!r}; pane showed {seen[-500:]!r}")
                time.sleep(0.3)

        wait_for("data as of", timeout_s=30)
        tmux_run("send-keys", "-t", "copy", "Enter")
        wait_for("Ticket URL: ", timeout_s=15)
        tmux_run("send-keys", "-t", "copy", "y")
        wait_for("copied ticket URL", timeout_s=15)
        shown = tmux_run("show-buffer")
        self.assertEqual(shown.returncode, 0, f"show-buffer reads: {shown.stderr}")
        self.assertEqual(
            shown.stdout.strip(),
            ticket_url,
            "the tmux buffer holds exactly the ticket URL",
        )

    def test_y_inside_tmux_with_clipboard_off_says_unverified(self):
        """y inside tmux with set-clipboard off reads as unverified.

        The binary runs in a pane of a real private tmux server
        (scratch socket, empty config) with ``set-clipboard off``;
        the session is created before ``window-size manual``.
        Pressing ``y`` on a Decision lands the ticket URL in
        ``tmux show-buffer`` (the buffer fills regardless), but a
        toast names ``copy sent, terminal did not answer``
        instead of claiming a copy. Skipped with a message when
        tmux is not installed.
        """
        if shutil.which("tmux") is None:
            self.skipTest("tmux not installed: tmux copy test skipped")
        port = self._stub_port()
        ticket_url = "https://example.com/repo-a/38"
        socket_name = f"korapy-tui-test-off-{os.getpid()}"
        tmux = ["tmux", "-L", socket_name, "-f", "/dev/null"]
        self.addCleanup(subprocess.run, tmux + ["kill-server"], capture_output=True)

        def tmux_run(*argv):
            return subprocess.run(tmux + list(argv), capture_output=True, text=True, timeout=30)

        new = tmux_run(
            "new-session",
            "-d",
            "-x",
            "80",
            "-y",
            "24",
            "-s",
            "copy",
            "--",
            str(BINARY),
            "--addr",
            f"127.0.0.1:{port}",
        )
        self.assertEqual(new.returncode, 0, f"the private server starts: {new.stderr}")
        self.assertEqual(
            tmux_run("set-option", "-g", "set-clipboard", "off").returncode,
            0,
            "the private server takes set-clipboard off",
        )
        self.assertEqual(
            tmux_run("set-option", "-g", "window-size", "manual").returncode,
            0,
            "the private server takes window-size manual",
        )

        def pane_text():
            return tmux_run("capture-pane", "-p", "-t", "copy").stdout

        def wait_for(needle, timeout_s):
            # The tmux cases poll the pane itself; the deadline only
            # scales with the measured load average, so a loaded host
            # waits longer instead of timing out on slow panes.
            timeout_s = shipgate.smoke_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            while True:
                seen = pane_text()
                if needle in seen:
                    return seen
                if time.monotonic() > deadline:
                    self.fail(f"timed out waiting for {needle!r}; pane showed {seen[-500:]!r}")
                time.sleep(0.3)

        wait_for("data as of", timeout_s=30)
        tmux_run("send-keys", "-t", "copy", "Enter")
        wait_for("Ticket URL: ", timeout_s=15)
        tmux_run("send-keys", "-t", "copy", "y")
        wait_for("copy sent, terminal did not answer", timeout_s=15)
        shown = tmux_run("show-buffer")
        self.assertEqual(shown.returncode, 0, f"show-buffer reads: {shown.stderr}")
        self.assertEqual(
            shown.stdout.strip(),
            ticket_url,
            "the tmux buffer holds exactly the ticket URL even when off",
        )

    def test_y_with_wedged_tmux_keeps_keys_working(self):
        """y against a wedged tmux server never freezes the keys.

        A stub named ``tmux`` that runs ``sleep 5`` shadows the
        real binary on PATH with ``$TMUX`` set, so the copy's wait
        would hold the event loop for the whole 1.5 s seam bound if
        it ran there. Pressing ``y`` on a Decision, Esc 0.1 s later,
        ``q`` 0.1 s after that (closing the popup) and ``q`` again
        quits with exit 0 in under 2 s from ``y``: Esc acted while
        the copy was still out, and the loop never waited on it. The
        orphaned ``sleep`` exits on its own; the suite tracks no
        grandchild.
        """
        stubdir = tempfile.mkdtemp(prefix="korapy-tui-stub-")
        self.addCleanup(shutil.rmtree, stubdir, ignore_errors=True)
        stub = os.path.join(stubdir, "tmux")
        with open(stub, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\nexec sleep 5\n")
        os.chmod(stub, 0o755)
        port = self._stub_port()
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
        self.addCleanup(os.close, master)
        env = dict(os.environ, TERM="xterm-256color")
        env.pop("TMUX_PANE", None)
        env["TMUX"] = "korapy-tui-wedged-stub"
        env["PATH"] = stubdir + os.pathsep + env.get("PATH", "")
        try:
            proc = subprocess.Popen(
                [str(BINARY), "--addr", f"127.0.0.1:{port}"],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
                start_new_session=True,
            )
        finally:
            os.close(slave)
        self.addCleanup(proc.kill)
        try:
            read_until(master, ENTER_ALTERNATE)
            read_until(master, b"data as of", timeout_s=30)
            os.write(master, b"\r")
            # The popup opens synchronously on Enter (unit and tmux
            # cases pin its content); a short sleep covers pty
            # delivery, keeping the timing budget meaningful.
            time.sleep(0.5)
            started = time.monotonic()
            os.write(master, b"y")
            time.sleep(0.1)
            os.write(master, b"\x1b")
            time.sleep(0.1)
            os.write(master, b"q")
            time.sleep(0.1)
            os.write(master, b"q")
            code = proc.wait(timeout=10)
            elapsed = time.monotonic() - started
            seen = self._drain(master, b"")
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q quits from Home after q closed the popup")
        self.assertLess(
            elapsed,
            2.0,
            f"the keys never waited on the wedged copy, took {elapsed:.2f}s",
        )
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")

    def test_cold_header_counts_down_the_backoff(self):
        """The cold header names the growing backoff, not the interval.

        Down from the very first poll with a 2 s interval, the first
        failed poll names a 2 s retry and the second names 4 s: the
        header walks the same doubling backoff the scheduler waits
        instead of repeating the bare interval. Later ticks repaint
        only the digit cell, so the second step is matched as the
        redrawn digit, not the whole sentence.
        """
        import socket

        poll_s = 2
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        proc, master = self._spawn_tui(port, poll_s=poll_s)
        try:
            seen = read_until(master, ENTER_ALTERNATE)
            started_at = time.monotonic()
            if b"retrying in 2 s" not in seen:
                seen += read_until(master, b"retrying in 2 s", timeout_s=30)
            read_until_redrawn_digit(master, 4, timeout_s=30)
            elapsed = time.monotonic() - started_at
            self.assertLessEqual(
                elapsed,
                2 * poll_s + 10,
                "the header names the next backoff step within two poll "
                f"intervals ({poll_s}s each) plus scheduling slack, took {elapsed:.1f}s",
            )
            os.write(master, b"q")
            code = proc.wait(timeout=10)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q still quits after the outage count")

    def test_r_refetches_within_one_second(self):
        """`r` forces a direct poll within one second.

        The worker reads the fleet through a direct `korapy snapshot
        --json` subprocess on a long interval: the startup probe reads
        once, then the fake records each direct read, so the count
        below measures only what `r` causes.
        """
        port = self._stub_port()
        scratch = tempfile.mkdtemp(prefix="korapy-smoke-refetch-")
        self.addCleanup(shutil.rmtree, scratch, True)
        reads_log = os.path.join(scratch, "reads.log")
        proc, master = self._spawn_tui(
            port, poll_s=60, extra_env={"KORAPY_SNAPSHOT_LOG": reads_log}
        )
        try:
            # The startup probe reads once directly: wait for it, so
            # the count below measures only what `r` causes. The long
            # interval sends nothing on its own afterwards.
            deadline = time.monotonic() + 10
            while read_count(reads_log) < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(read_count(reads_log), 1, "the startup poll read directly")
            before = read_count(reads_log)
            pressed = time.monotonic()
            os.write(master, b"r")
            deadline = pressed + 1.0
            while read_count(reads_log) <= before and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreater(
                read_count(reads_log),
                before,
                "no direct read followed `r` within one second",
            )
            os.write(master, b"q")
            code = proc.wait(timeout=10)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q quits cleanly after the refetch")

    def test_osc11_reply_selects_light_theme_without_touching_the_screen(self):
        """A terminal that answers OSC 11 picks the light theme cleanly.

        The stub terminal answers the background query with white, so
        the needs-you tone paints the light ``you`` token
        (``38;2;138;63;184``) and never the dark one. No search or
        command line opens (the old cooked read leaked the reply into
        the event loop as ``:ffff/...``), no caret-notation echo
        (``^[``) and no reply fragment reaches the screen, and the
        first ``q`` quits cleanly.
        """
        port = self._stub_port()
        query_env = {"NO_COLOR": None, "COLORTERM": "truecolor", "COLORFGBG": None}
        proc, master = self._spawn_tui(port, extra_env=query_env)
        try:
            seen = read_until(master, OSC11_QUERY, timeout_s=10)
            # A light terminal answers: white, closed with BEL.
            os.write(master, b"\x1b]11;rgb:ffff/ffff/ffff\x07")
            seen += read_until(master, ENTER_ALTERNATE, timeout_s=10)
            if b"data as of" not in seen:
                seen += read_until(master, b"data as of", timeout_s=30)
            seen = self._drain(master, seen)
            self.assertNotIn(b"^[", seen, "the reply is never echoed to the screen")
            self.assertNotIn(b"rgb:", seen, "no reply fragment reaches the screen")
            self.assertNotIn(b"(no matches)", seen, "no search or command line opened")
            self.assertIn(
                b"38;2;138;63;184",
                seen,
                "the light reply paints the light you token",
            )
            self.assertNotIn(
                b"38;2;199;146;234",
                seen,
                "no dark token leaks into the light screen",
            )
            os.write(master, b"q")
            code = proc.wait(timeout=10)
            seen = self._drain(master, seen)
        finally:
            try:
                proc.kill()
            except OSError:
                pass

        self.assertEqual(code, 0, "q quits with exit 0 without needing Enter")
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")

    def test_silent_terminal_starts_on_the_query_budget(self):
        """A terminal that never answers still starts, falling back dark.

        Nothing is written back to the query, so the 100 ms read times
        out; the query still goes out first and the alternate screen
        still arrives promptly, and the needs-you tone paints the
        dark ``you`` token (``38;2;199;146;234``).
        """
        port = self._stub_port()
        query_env = {"NO_COLOR": None, "COLORTERM": "truecolor", "COLORFGBG": None}
        proc, master = self._spawn_tui(port, extra_env=query_env)
        try:
            started = time.monotonic()
            seen = read_until(master, OSC11_QUERY, timeout_s=10)
            seen += read_until(master, ENTER_ALTERNATE, timeout_s=10)
            self.assertLess(
                time.monotonic() - started,
                8.0,
                "startup never waits out a silent terminal",
            )
            if b"data as of" not in seen:
                seen += read_until(master, b"data as of", timeout_s=30)
            seen = self._drain(master, seen)
            self.assertIn(
                b"38;2;199;146;234",
                seen,
                "the silent terminal paints the dark you token",
            )
            self.assertNotIn(
                b"38;2;138;63;184",
                seen,
                "no light token leaks into the dark fallback",
            )
            os.write(master, b"q")
            code = proc.wait(timeout=10)
            seen = self._drain(master, seen)
        finally:
            try:
                proc.kill()
            except OSError:
                pass

        self.assertEqual(code, 0, "q quits with exit 0 without needing Enter")
        self.assertIn(LEAVE_ALTERNATE, seen, "exit leaves the alternate screen")

    def test_signals_restore_the_terminal(self):
        """SIGTERM, SIGHUP and SIGINT restore the terminal first.

        Each signal kills the binary without running `Drop`, so the
        watcher restores first and the process exits with 128 plus
        the signal number, with the terminal cooked again afterwards.
        """
        port = self._stub_port()
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=signum):
                proc, master = self._spawn_tui(port)
                try:
                    seen = read_until(master, ENTER_ALTERNATE)
                    proc.send_signal(signum)
                    code = proc.wait(timeout=10)
                    seen = self._drain(master, seen)
                finally:
                    try:
                        proc.kill()
                    except OSError:
                        pass

                self.assertEqual(
                    code, 128 + signum, f"signal {signum} exits with 128 plus the signal number"
                )
                self.assertIn(LEAVE_ALTERNATE, seen, f"signal {signum} leaves the alternate screen")
                self.assertIn(SHOW_CURSOR, seen, f"signal {signum} shows the cursor again")
                lflag = termios.tcgetattr(master)[3]
                self.assertTrue(
                    lflag & termios.ECHO and lflag & termios.ICANON,
                    f"raw mode is off after signal {signum}: echo and canonical mode are back",
                )

    def test_keys_work_while_the_first_request_pends(self):
        """Keys, not the first request, own the event loop at start.

        The fake direct read holds 8 s, past the 5 s read timeout, so
        the first request pends while `Tab` then `?` go out at once:
        the help overlay must paint before the slow sentence does. A
        loop blocked on the first poll would hold both keys until the
        timeout, so the slow sentence would land first. Input rides
        one channel in order, so the help overlay proves the earlier
        `Tab` folded too.
        """
        port = self._stub_port()

        proc, master = self._spawn_tui(port, direct_delay_s=8)
        try:
            seen = read_until(master, ENTER_ALTERNATE, timeout_s=20)
            os.write(master, b"\t?")
            pressed = time.monotonic()
            # The help line can reach the screen split anywhere
            # (the diff painter only repaints changed cells), so the
            # needle tolerates SGR/cursor-move gaps instead of
            # requiring the contiguous phrase.
            seen += read_until_pattern(
                master,
                gap_pattern(b"every version 1 key"),
                timeout_s=10,
            )
            reacted = time.monotonic() - pressed
            self.assertLess(
                reacted,
                0.3,
                f"keys act while the first request pends, took {reacted:.2f}s",
            )
            self.assertNotIn(
                b"Server slow",
                seen,
                "the help overlay paints before the pending request times out",
            )
            os.write(master, b"\x1b")
            time.sleep(0.5)
            os.write(master, b"q")
            code = proc.wait(timeout=10)
        finally:
            try:
                proc.kill()
            except OSError:
                pass
        self.assertEqual(code, 0, "q still quits after the help overlay")


class SmokeHarness(unittest.TestCase):
    """The smoke harness itself: the freshness gate and the stub's
    version answer. These run with no binary and no terminal."""

    def test_freshness_passes_a_newer_binary(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            binary = scratch / "korapy-tui"
            source = scratch / "view.rs"
            binary.write_bytes(b"binary")
            source.write_text("source")
            old = time.time() - 60
            os.utime(source, (old, old))
            fresh, reason = binary_freshness(binary, [source])
            self.assertTrue(fresh, f"a newer binary is fresh: {reason}")

    def test_freshness_refuses_a_newer_source(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            binary = scratch / "korapy-tui"
            source = scratch / "view.rs"
            binary.write_bytes(b"binary")
            source.write_text("source")
            old = time.time() - 60
            os.utime(binary, (old, old))
            fresh, reason = binary_freshness(binary, [source])
            self.assertFalse(fresh, "an edited source stales the binary")
            self.assertIn("make tui", reason)

    def test_freshness_names_a_missing_binary(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            fresh, reason = binary_freshness(scratch / "korapy-tui", [])
            self.assertFalse(fresh)
            self.assertIn("make tui", reason)

    def test_stub_version_matches_the_built_and_fixture_schemas(self):
        """The stub must advertise the schema the binary was built
        for (and the fixture it serves): a stale version parks the
        app in its sticky schema warning, where no outage sentence
        ever flips the header."""
        import json
        import re

        stub = json.loads(StubHandler.version_body)
        fixture = json.loads(FIXTURE.read_bytes())
        constants = (ROOT / "tui" / "src" / "constants.rs").read_text()
        found = re.search(r"BUILT_SCHEMA_VERSION: u32 = (\d+);", constants)
        assert found is not None, "constants.rs names the built-for schema"
        built = int(found.group(1))
        self.assertEqual(
            stub["schema_version"],
            built,
            "the stub advertises the built-for schema",
        )
        self.assertEqual(
            fixture["schema_version"],
            built,
            "the served fixture carries the built-for schema",
        )


if __name__ == "__main__":
    unittest.main()
