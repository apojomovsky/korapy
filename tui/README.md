# korapy-tui

A read-only terminal dashboard for `korapy serve`, designed in
`docs/20-tui-dashboard.md`. It polls `GET /v1/snapshot` on loopback,
formats only what the snapshot sends, and quits from Home with `q`.
It sends only GET requests, except the `y` copy path named in
`docs/20-tui-dashboard.md` section 2.1. The full key map
lives in `docs/20-tui-dashboard.md` section 3; press `?` in the TUI
for the help overlay.

## Keys

The Agents screen:

- `a` opens the Agents screen from Home (`:agents` does the same):
  one ruled table of every agent with its ticket, project, role,
  starter, running time, model, doing and title, grouped by status
  with a divider and a count per group. Rows sort by running time
  longest first; `s` cycles the sort, `S` reverses it, and the
  bottom border names the sort. `Esc` and `q` go back Home, never
  quitting. `Enter` opens the popup for the row (`Enter` inside
  opens the per-agent view), `L` opens the popup straight on its
  Log tab, `p`
  opens the peek below the table (120x40 and up) and pins follow,
  `y` yanks the row's ticket URL and `Y` yanks its reference
  (`repo#n`), `za` folds the ended rows, and
  `/` searches ticket, title, role, project and started-by. A
  detail line at the foot of the table follows the selection;
  zero agents reads `No agents running.` plus the `Next starts`
  list. Under 60 columns each row becomes two lines.
  `korapy-tui --plain agents` prints the same table once with
  lowercase heads, columns padded to the widest cell, group
  dividers and uncut values, for pasting
  into a chat. `korapy-tui agents` opens the table instead of Home.

Search and the command line:

- `/` starts incremental search, `Enter` keeps the query, `n` / `N`
  step to the next / previous match, `Esc` drops the query and
  restores the cursor to where it sat before `/` opened. Matches
  highlight and jump; rows are never hidden or re-sorted. `/` and
  `:` close an open help overlay first instead of opening under it.
- `:` opens the command line: `:q` quits, `:theme dark|light|auto`
  switches the theme, `:ascii` switches to the ASCII glyphs, `:help`
  opens the help overlay, and any other text is a go-to query:
  `:42` (or `:repo-a#41`) jumps to that ticket's row, `:4` lists
  every ticket containing it above the line and `Enter` takes the
  first. A query with no match prints one short feedback line
  instead of staying silent. `Esc` drops the line. The hint bar
  lists `/` and `:` at 80 columns and up.

`Enter` opens a modal popup over a dimmed Home (one focus: Home's
frame goes thin while it is open): a Decision shows its
question with the numbered options and the recommended one
pre-selected, a running agent shows its facts with the last peek
lines, and anything else shows its why and do with the URL.
`Tab` / `Shift-Tab` switch the `Summary`, `Log`
and `Peek` tabs (`L` jumps straight to `Log`); `j` / `k` / `g` /
`G` / `Ctrl-d` / `Ctrl-u` move the answer row or scroll, `1`–`9`
pick an option, `d` opens the discuss box, `o` the own-answer box
and `Enter` chooses (the confirm line sends through
`korapy answer` scoped with `--root` to the snapshot header's ops
root, opening the full agent view on an agent popup),
`m` on the confirm line adds a note to the pick,
`y` yanks the URL and `Y` the reference, `r`
refetches (snapshot, peek and timeline), `?`
shows help in place (`Esc` returns), `Esc` steps back (confirm
line, text box with the draft kept, help in place, closed) and `q`
closes. A ticket carrying a risky label (`security`, `money`,
`public-interface`) shows the confirm screen printing why instead:
`Enter` never sends `--confirm` on its own, and `y` yanks the
exact command to run elsewhere. The `Log` tab shows the ticket's
progress as twelve steps with `STATE`, `STEP`, `WHEN`, `FOR` and
`DETAIL` columns (from the snapshot until `GET /v1/timeline`
answers, with an `older data` note when the fetch fails).
Outcomes (copies, refetches, peek misses, answers) read as a
toast bottom-right above the hint bar: success 2 s, error 4 s, a
new toast replacing the old. `?` alone opens the same keys as a
heavy-boxed help popup over the dimmed Home, grouped per mode with
the key rows scrollable (`j`/`k` and the page keys) under the pinned
legend.

## Display

- `--plain` (or a stdout that is not a tty) prints the Home view once
  as plain lines, with no hint bar, and exits: 0 with data, 3 when
  the server is unreachable. `--plain agents` prints the Agents
  table instead, with lowercase heads and uncut values.
  `--plain log <ref>` prints one ticket's Log ladder (a header
  line, the `now:` line and the table) with the now step bold, 1
  when the snapshot names no such ticket, 4 on a bad ref.
  `--plain peek` prints the selected agent's peek pane once, the
  same laid-out rows with no box.
  `--plain choices <ref>` prints one decision's answer choices
  once (its numbered options with the recommended mark, the
  discuss and own-answer rows, and who would act on an answer),
  refusing with a sentence on a saved copy, a dead server or a
  stale read.
- `--ascii` uses the ASCII glyph set; a non-UTF-8 locale or
  `TERM=linux` falls back to it automatically. The fallback resolves
  once at startup, alongside the theme and the colour depth.
  A zero-width-joiner family emoji measures 2 columns in display
  width but some terminals draw 4, so its row can drift;
  `--ascii` is the way out.
- `--color auto|16|256|truecolor` picks the colour depth
  (default `auto`: the 16 named colours, following the user's
  terminal theme; `truecolor` on `COLORTERM=truecolor` or `24bit`).
  Body text is the terminal default foreground, never forced, and
  the screen paints per cell: the glyph plus kind word in the tone,
  counts bold in theirs. `NO_COLOR` (when set and non-empty; an
  empty one does not disable colour) drops colour entirely; the
  meaning stays carried by glyphs, words, bold and reverse.
- `--theme dark|light|auto` picks the theme at truecolor and 256
  (`auto` reads `COLORFGBG`, then asks the terminal with an OSC 11
  background query, defaulting to dark). Nothing is persisted:
  every launch re-reads the flags and the environment. The `?`
  help overlay ends with the detected line (`colour: 16 (COLORTERM
  unset), theme dark`).

## Copying

`y` on a needs-you row (or in its Enter popup) copies the shown
ticket URL: the server-sent ticket URL when one reads, else the
dashboard URL under the polled address. On an agent row (the
Agents screen, the Home Running-now focus, or the agent view)
`y` copies the dashboard address for the row's ticket under the
polled address instead. `Y` copies the reference (`repo#n`)
wherever a ticket reads: the needs-you cursor's ref, else the
selected agent row's. A ticketless row
(or a missing ref) flashes `nothing to yank: this item names no
link` instead of copying.
Inside tmux (`$TMUX`
set and non-empty) the URL is piped into `tmux load-buffer -w -`
on stdin on a worker thread, so tmux owns the clipboard write
without ever freezing keys; that route works with the stock
`allow-passthrough off` plus `set-clipboard` set, on tmux 3.2 or
newer (the `-w` flag needs 3.2). A `load-buffer` success also
reads `tmux show-options -gv set-clipboard`: a server reporting
`off` still reads as unverified (the toast says `copy sent,
terminal did not answer`). When the tmux route fails
the TUI still sends an OSC 52 sequence to the terminal (plain,
then wrapped in tmux's DCS passthrough, which needs
`allow-passthrough on`); outside tmux only the plain OSC 52
send runs, and a send is never a verified copy. A toast
bottom-right says what happened (`copied ticket URL, N chars`,
`copy sent, terminal did not answer`, or `copy failed` with the
reason: `tmux is too old: needs 3.2 or newer`,
`no clipboard route`, `tmux did not answer`, `over 100 KB`,
`control characters`): success stays 2 s, failure 4 s, and the
prompt row stays clear. Every status line fits in 80
columns with a normal URL; a longer URL truncates at the draw
layer, never the verdict words. The same copying notes live in
the `?` help overlay. The payload is exactly the shown URL,
bounded at 100 KB, and `tmux` is the one subprocess binary the
TUI runs (see `docs/20-tui-dashboard.md`, section 2.1).

## Flags

Every flag, as `korapy-tui --help` prints:

```text
korapy-tui: the read-only terminal dashboard for `korapy serve`

Usage: korapy-tui [--addr HOST:PORT] [--poll-s SECS] [--plain] [--ascii] [agents | log <ref> | peek | choices <ref>]
                   [--theme dark|light|auto] [--color auto|16|256|truecolor]
                   [--no-saved-copy] [--read-only] [--verbose] [--version] [--help]

Flags:
  --addr HOST:PORT  the loopback server to poll (default 127.0.0.1:8420)
  --poll-s SECS     snapshot poll interval in seconds (default 5)
  --connect-timeout-s SECS  connect timeout in seconds (default 3)
  --read-timeout-s SECS    read timeout in seconds (default 5)
  --plain           print once as plain lines and exit (Home, the
                    agents table with `agents`, one ticket's Log
                    ladder with `log <ref>`, the selected agent's
                    peek with `peek`, one decision's choices with
                    `choices <ref>`)
  agents            open the Agents screen instead of Home (with
                    `--plain`, print its table and exit)
  log <ref>         print one ticket's Log ladder and exit (with
                    `--plain`; `repo#number`, e.g. `log repo-a#41`)
  choices <ref>     print one decision's answer choices and exit
                    (with `--plain`; `repo#number`)
  peek              with `--plain`, print the selected agent's peek
                    rows and exit (no interactive peek screen)
  --ascii           use the ASCII glyph set
  --theme dark|light|auto
                    pick the theme (default auto)
  --color auto|16|256|truecolor
                    colour depth (default auto: 16 named colours,
                    truecolor on COLORTERM=truecolor or 24bit)
  --no-saved-copy   never read or write the saved copy
  --read-only       show the exact korapy answer command instead
                    of running it (options still show)
  --verbose         one debug line per ignored saved copy
  --version         print the crate version and the built-for pair
  --help            print this help and exit
```

## Saved copies

After every good snapshot the TUI writes one saved copy per server
address (`--addr`) under the cache dir, owner-only (the file `0600`,
its directory `0700`), atomically and at most once every 10 seconds.
At start, before the first request, a valid copy for this address
renders at once with the header showing `saved copy, <age>` in place
of `data as of ...`, and every pane title carries the `(saved)` mark;
the first live answer replaces it with no residue, while a failed
first request keeps it and adds the down sentence with the retry
countdown (the slow sentence with the elapsed read when the build
outlasts the read timeout). `Enter` on a Decision shows the popup
and `y` still works; the dashboard answer
flow must refuse while the copy shows (issue #1596 tracks that wiring),
and `r` refetches at once. Pass `--no-saved-copy` (or set `KORAPY_TUI_NO_SAVED_COPY=1`,
for shared machines) and the TUI neither reads nor writes the file.
`korapy doctor` checks the saved-copy directory and file modes with
its `tui-saved-copy` row.

## Build

A person's `make tui` builds natively with cargo when it is on PATH (DOCKER=1 forces the Docker build), with no lane queue unless `LANE=1` opts in.

With cargo on PATH the build compiles natively, prints progress and
the elapsed time, and installs `tui/target/korapy-tui` atomically.
With no cargo on PATH, or with `DOCKER=1`, the build falls back to
Docker (no Rust toolchain needed on the host). From the
repository root:

```bash
make tui
```

The fallback builds `korapy-tui:local` from `tui/Dockerfile` (base
image pinned by digest, recorded after a real pull) and copies the
release binary out to `tui/target/korapy-tui` on the host. The
Docker build runs with at most two jobs, as do the host steps of
`make tui-check`; the first build fetches the pinned
crates, later builds run `cargo test --offline --locked`. Only the
crate registry is cached between builds: compiled artifacts are
rebuilt from the image's own sources, so one worktree can never
reuse another's. The
export is a glibc binary (the slim image carries no musl target
toolchain); on a host with an older glibc, rebuild it there.

## Check

Whoever touches `tui/` runs the Rust gate from the repository root:

```bash
make tui-check
```

That runs, in order: `cargo fmt --check`, clippy with warnings
as errors, and the test suite (all offline and locked), then the
image's own test stage (`docker buildx build --target build`,
through the host test lane when the lane switch is set) so the container suite
gates TUI work.
Without Docker on the host, the image stage prints a skip note
and the gate passes on the host suite; with Docker installed but
its daemon unreachable, the image stage fails. `make check` (the
Python gate) neither builds nor tests the TUI, and the korapy
wheel and sdist contain no `tui/` member (pinned by
`tests/test_dist.py`).

## Version

`korapy-tui --version` prints the crate version plus the API and
schema pair the binary was built against:

```text
korapy-tui 0.1.0 (api 1 schema 14)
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
