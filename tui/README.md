# korapy-tui

A read-only terminal dashboard for `korapy serve`, designed in
`docs/20-tui-dashboard.md`. It polls `GET /v1/snapshot` on loopback,
formats only what the snapshot sends, and quits from Home with `q`.
It sends only GET requests and holds no write path. The full key map
lives in `docs/20-tui-dashboard.md` section 3; press `?` in the TUI
for the help overlay.

## Keys

Search and the command line:

- `/` starts incremental search, `Enter` keeps the query, `n` / `N`
  step to the next / previous match, `Esc` cancels. Matches highlight
  and jump; rows are never hidden or re-sorted.
- `:` opens the command line: `:q` quits, `:theme dark|light|auto`
  switches the theme, `:ascii` switches to the ASCII glyphs, `:help`
  opens the help overlay, and `:42` (or `:repo-a#41`) jumps to that
  ticket's row (a prefix like `:4` jumps to the first row whose
  ticket contains it). `Esc` drops the line; unknown commands stay
  quiet.

## Display

- `--plain` (or a stdout that is not a tty) prints the Home view once
  as plain lines and exits: 0 with data, 3 when the server is
  unreachable.
- `--ascii` uses the ASCII glyph set; a non-UTF-8 locale or
  `TERM=linux` falls back to it automatically.
- `--theme dark|light|auto` picks the theme (`auto` reads
  `COLORFGBG`, defaulting to dark). `NO_COLOR` drops colour entirely;
  the meaning stays carried by glyphs and words. Nothing is
  persisted: every launch re-reads the flag and the environment.

## Build

Building needs Docker only (no Rust toolchain on the host). From the
repository root:

```bash
make tui
```

This builds `korapy-tui:local` from `tui/Dockerfile` (base image
pinned by digest, recorded after a real pull) and copies the
release binary out to `tui/target/korapy-tui` on the host. The
Rust build runs with at most two jobs, in Docker and in
`make tui-check` alike; the first build fetches the pinned
crates, later builds run `cargo test --offline --locked`. The
export is a glibc binary (the slim image carries no musl target
toolchain); on a host with an older glibc, rebuild it there.

## Check

Whoever touches `tui/` runs the Rust gate from the repository root:

```bash
make tui-check
```

That is `cargo fmt --check` plus clippy with warnings as errors plus
the test suite, all offline and locked. `make check` (the Python
gate) neither builds nor tests the TUI, and the korapy wheel and
sdist contain no `tui/` member (pinned by `tests/test_dist.py`).

## Version

`korapy-tui --version` prints the crate version plus the API and
schema pair the binary was built against:

```text
korapy-tui 0.1.0 (api 1 schema 11)
```

Rebuild the TUI against a new server pair after a schema bump; the
Python test `tests/test_tui_contract.py` fails until the constants
in `tui/src/constants.rs` match `serve.API_VERSION` and
`snapshot.SCHEMA_VERSION` again.

## Install

Installing is a separate step from building, and a maintainer
approval gate: one maintainer approval covers one install of one
built binary on one host, and a rebuilt binary is a new install.

Copy the built binary to a directory already on the operator's
PATH:

```bash
cp tui/target/korapy-tui ~/.local/bin/korapy-tui
```

The install is that file copy and nothing else: no systemd unit, no
change to any home config, no `system-deps.toml` entry. Removal is
the reverse file operation. The TUI writes no files of its own in
version 1 (no config, no cache, no history).

Running it needs a `korapy serve` on the same host (or `--addr`
naming another loopback serve). With none, the TUI shows its
no-snapshot-yet state and retries; that is not an install failure.
