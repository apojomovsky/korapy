"""The verb manifest: every public `korapy` verb declared once.

Each entry names one runnable verb path (``name``) with the summary
its parser help prints, its positional ``args`` and option ``flags``,
whether the default invocation only reads (``access`` ``read``) or
may change something (``write``), whether it supports ``--json``,
that JSON shape's ``json_schema`` version, and the ``exit_codes`` it
can return. Exit code meanings stay in one place, `AGENTS.md`
(0 success, 1 nothing to do or a gate said no, 2 race lost, 3
unreachable, 4 usage, 75 no free slot).

``json_schema`` is the version stamped in the document where the
verb stamps one (snapshot 9, the rest 1); everywhere else it is 1,
meaning the shape this tree prints. A shape change bumps the
entry's version in the same PR.

The parser, `docs/commands.md`, the help text and `korapy verbs
--json` are checked against this table (see `tests/test_verbs.py`),
so a verb added to one and not the other fails. `heavy run`
replays the queued command's own exit code on top of the listed
ones.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from typing import TypedDict

#: The version of the `verbs --json` document itself.
SCHEMA_VERSION = 1


class Verb(TypedDict):
    """One manifest row: the declared contract of a runnable verb path."""

    name: str
    summary: str
    args: list[str]
    flags: list[str]
    access: str
    supports_json: bool
    json_schema: int | None
    exit_codes: list[int]


#: Every runnable verb path, one entry each. `summary` must equal the
#: parser help, `flags` the parser options sans `-h`/`--help`, and
#: `args` the positional dests, all checked by `tests/test_verbs.py`.
VERBS: tuple[Verb, ...] = (
    {
        "name": "deps",
        "summary": ("check the host programs korapy needs; print how to install what is missing"),
        "args": [],
        "flags": [],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "config show",
        "summary": "every setting with its resolved value",
        "args": [],
        "flags": ["--origin", "--repo", "--root"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "paths",
        "summary": "the directories korapy keeps on this host",
        "args": ["name"],
        "flags": ["--mkdir"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "projects",
        "summary": (
            "the registered projects and their live agents "
            "(counted with the host registry settings)"
        ),
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "projects share",
        "summary": ("show or set the fleet shares between projects (weight percentages)"),
        "args": ["assignments"],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "prose",
        "summary": "list and verify added comment blocks",
        "args": [],
        "flags": ["--base", "--verify"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "push",
        "summary": "push the branch, verify the remote ref, retry once",
        "args": ["branch"],
        "flags": ["--remote"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "budget",
        "summary": "derive a reviewer dispatch's time budget from the diff scope",
        "args": [],
        "flags": ["--base", "--repo", "--root"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "init",
        "summary": "detect the project and write korapy.toml",
        "args": ["path"],
        "flags": [
            "--cap",
            "--force",
            "--no-register",
            "--ops",
            "--ops-name",
            "--plan",
            "--runtime",
            "--set",
            "--test-cmd",
            "--yes",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "uninit",
        "summary": "remove the hooks and registration `korapy init` wrote",
        "args": ["path"],
        "flags": ["--ops", "--ops-name", "--plan"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "coord acquire",
        "summary": "take the lease when free",
        "args": [],
        "flags": ["--holder", "--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord status",
        "summary": "holder, pid liveness, heartbeat age, generation",
        "args": [],
        "flags": ["--json", "--project"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "coord heartbeat",
        "summary": "refresh the heartbeat when the generation is current",
        "args": [],
        "flags": ["--generation", "--project", "--quiet"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord release",
        "summary": "drop the lease when the generation is current",
        "args": [],
        "flags": ["--generation", "--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord takeover",
        "summary": "take a live lease (a human confirms first)",
        "args": [],
        "flags": ["--force", "--holder", "--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "coord log",
        "summary": "append one logbook entry",
        "args": ["kind", "text"],
        "flags": ["--coord-generation", "--project", "--ref"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord followup add",
        "summary": "open a follow-up",
        "args": ["text"],
        "flags": ["--coord-generation", "--project", "--ref"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord followup done",
        "summary": "close a follow-up",
        "args": ["followup_id"],
        "flags": ["--coord-generation", "--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord followup list",
        "summary": "list open follow-ups",
        "args": [],
        "flags": ["--project"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "coord handoff",
        "summary": "a handoff entry for the next instance",
        "args": ["text"],
        "flags": ["--coord-generation", "--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 4],
    },
    {
        "name": "coord brief",
        "summary": "everything a fresh instance needs",
        "args": [],
        "flags": ["--entries", "--json", "--project"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "coord wait",
        "summary": "block until a coordinator event exists",
        "args": [],
        "flags": ["--json", "--project", "--timeout"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "coord events",
        "summary": "list coordinator events (unresolved unless --all)",
        "args": [],
        "flags": ["--all", "--follow", "--json", "--project", "--timeout"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "coord ack",
        "summary": "resolve one coordinator event",
        "args": ["event_id"],
        "flags": ["--project"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "decision record",
        "summary": "record a decision: file, comment, label, logbook",
        "args": ["repo", "number"],
        "flags": [
            "--confidence",
            "--decision",
            "--follow-up",
            "--open",
            "--project",
            "--reopen-when",
            "--reversible",
            "--settles",
            "--why",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 3, 4],
    },
    {
        "name": "disk",
        "summary": (
            "disk pressure and the reclaim plan; --apply removes safe pr-body and session rows"
        ),
        "args": [],
        "flags": ["--apply", "--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "drive",
        "summary": "run one dispatch pass over the board store",
        "args": [],
        "flags": ["--json", "--plan"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "drive install-timer",
        "summary": "install and enable the user timer that repeats the pass",
        "args": [],
        "flags": ["--plan"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 3, 4],
    },
    {
        "name": "freeze start",
        "summary": "hold the loop now, wait until no agent is live",
        "args": [],
        "flags": ["--reason", "--until"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "freeze end",
        "summary": "drop the freeze and resume dispatch",
        "args": [],
        "flags": [],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "hub add-host",
        "summary": "mint a host id and its bearer token (prints the token once)",
        "args": [],
        "flags": ["--id"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub remove-host",
        "summary": "drop a host: bump the membership epoch and release its claims",
        "args": [],
        "flags": ["--id"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub release",
        "summary": "force-release one ticket's claim (operator override)",
        "args": ["repo", "number"],
        "flags": ["--reason"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub rotate-token",
        "summary": "revoke one host's token and mint its replacement",
        "args": [],
        "flags": ["--id"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub heartbeat",
        "summary": (
            "renew this host's held hub claims every hub.heartbeat_s (one beat with --once)"
        ),
        "args": [],
        "flags": ["--once"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub install-timer",
        "summary": (
            "install the heartbeat timer: post `hub heartbeat --once` every hub.heartbeat_s"
        ),
        "args": [],
        "flags": [],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub serve",
        "summary": "run the hub claim service",
        "args": [],
        "flags": ["--bind", "--port"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub export",
        "summary": (
            "write the hub's movable state as JSON (hosts, claims with epochs, no secrets)"
        ),
        "args": [],
        "flags": ["--file"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub import",
        "summary": "load an export into a fresh hub, keeping epochs",
        "args": [],
        "flags": ["--file"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "hub backup",
        "summary": "copy the hub database to PATH (never clobbers)",
        "args": [],
        "flags": ["--to"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "gc",
        "summary": (
            "plan-only hygiene audit: landed, superseded and merged branches, worktree cleanup"
        ),
        "args": [],
        "flags": ["--apply", "--json", "--repo"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "review record",
        "summary": "state a verdict on one commit",
        "args": ["repo", "number"],
        "flags": [
            "--author",
            "--commit",
            "--finding",
            "--question",
            "--reviewer",
            "--session",
            "--verdict",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "review show",
        "summary": "the record a commit has, or inherits",
        "args": ["repo", "number"],
        "flags": ["--commit", "--forge-repo", "--head", "--json", "--pr"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "merge",
        "summary": "merge one PR after proving it mergeable, one merger per repo",
        "args": ["repo", "number"],
        "flags": [
            "--forge-repo",
            "--head",
            "--json",
            "--method",
            "--plan",
            "--pr",
            "--skip",
            "--timeout",
            "--wait",
        ],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "agent register",
        "summary": "record a live agent (idempotent)",
        "args": ["agent_id"],
        "flags": [
            "--model",
            "--note",
            "--number",
            "--parent",
            "--pid",
            "--project",
            "--repo",
            "--runtime",
            "--transcript",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "agent heartbeat",
        "summary": "refresh last-seen and the activity note",
        "args": ["agent_id"],
        "flags": ["--note", "--number", "--project", "--repo"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "agent done",
        "summary": "close the entry",
        "args": ["agent_id"],
        "flags": ["--outcome", "--pr"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "agent list",
        "summary": "agents that are not gone",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "board sweep",
        "summary": "bring every card back in step with its issue, to completion",
        "args": ["repo"],
        "flags": ["--apply", "--plan"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "gh-calls",
        "summary": (
            "summarize the paced gh calls: per caller and minute, throttled, by query shape"
        ),
        "args": [],
        "flags": ["--by-shape", "--json", "--since"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
    {
        "name": "github setup",
        "summary": (
            "create the missing board labels on the tracker, "
            "provision the board for board entries, and write the mapping"
        ),
        "args": ["repo"],
        "flags": [
            "--area",
            "--board",
            "--board-owner",
            "--board-title",
            "--plan",
            "--pool",
            "--populate",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "github pr-state",
        "summary": "print one pull request's state",
        "args": ["repo", "number"],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "github pr-merge",
        "summary": "merge one pull request pinned to its head, under the merger lock",
        "args": ["repo", "number"],
        "flags": ["--head", "--method"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "github issue-labels",
        "summary": ("list one item's labels, or add or remove one loop-owned label"),
        "args": ["repo", "number"],
        "flags": ["--add", "--remove"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "github comment",
        "summary": "post a comment on one item unless the expect line is posted",
        "args": ["repo", "number"],
        "flags": ["--body", "--body-file", "--expect"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "github rate-limit",
        "summary": "print the remaining quota and reset per resource",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "heavy run",
        "summary": "queue one heavy command and run it in a transient scope",
        "args": ["command"],
        "flags": ["--bypass", "--json", "--plan", "--role", "--timeout"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4, 75],
    },
    {
        "name": "heavy status",
        "summary": "holders, waiters, learned costs and recent rows",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "heavy rollup",
        "summary": "regenerate the portable per-key cost summary",
        "args": [],
        "flags": ["--out"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "quota",
        "summary": "the provider pool and its quota ledger",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "quota refresh",
        "summary": "run the readers, record readings or failures",
        "args": ["provider"],
        "flags": ["--json"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "quota mark",
        "summary": "block a provider until a reset",
        "args": ["provider"],
        "flags": ["--reason", "--until"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "quota unmark",
        "summary": "release a provider's mark early",
        "args": ["provider"],
        "flags": ["--reason"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "repo rename",
        "summary": "migrate the store's keys to the renamed repo",
        "args": ["old", "new"],
        "flags": ["--plan"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "serve",
        "summary": (
            "run the read-only dashboard API on loopback "
            "(a wider bind needs --allow-remote and a token)"
        ),
        "args": [],
        "flags": [
            "--allow-origin",
            "--allow-remote",
            "--bind",
            "--new-token",
            "--port",
            "--snapshot-file",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 2, 3, 4],
    },
    {
        "name": "snapshot",
        "summary": (
            "one read-only view of the host: agents, quota, capacity, "
            "resources, disks, drive, github, tickets, projects, needs_you, "
            "attention, plan, holds and limits"
        ),
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 9,
        "exit_codes": [0, 3, 4],
    },
    {
        "name": "sync",
        "summary": "feed the board store from the tracker's change feed",
        "args": ["repo"],
        "flags": ["--audit", "--json", "--push", "--resync"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "leakcheck",
        "summary": ("scan messages, branch, body and added diff lines for private terms"),
        "args": [],
        "flags": ["--base", "--body", "--json", "--ops"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "takeoff",
        "summary": (
            "the project-level gate before a PR: worktree, commits, body, leak, review, checks"
        ),
        "args": ["path"],
        "flags": ["--body", "--json", "--ops", "--plan", "--skip", "--test"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "mirror",
        "summary": "push the board store's queued writes into the tracker",
        "args": ["repo"],
        "flags": ["--json", "--limit"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "why",
        "summary": "explain why one ticket is stuck, from local state only",
        "args": ["repo", "number"],
        "flags": ["--json", "--last"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "new",
        "summary": "scaffold a minimal project directory",
        "args": ["name"],
        "flags": [
            "--cap",
            "--create-remote",
            "--default-branch",
            "--force",
            "--ops",
            "--ops-name",
            "--owner",
            "--path",
            "--plan",
            "--public",
            "--resume",
            "--runtime",
            "--set",
            "--template",
            "--template-dir",
            "--test-cmd",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 3, 4],
    },
    {
        "name": "profile list",
        "summary": "every named profile with its runtime and chains",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "profile show",
        "summary": "the resolved profile for a ticket and role, with provenance",
        "args": [],
        "flags": ["--json", "--repo", "--role", "--ticket"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "profile set",
        "summary": "write a local selection or temporary override",
        "args": ["name"],
        "flags": [
            "--global",
            "--project",
            "--reason",
            "--role",
            "--temp",
            "--ticket",
            "--until",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "profile reset",
        "summary": "remove a local selection, pin or override",
        "args": [],
        "flags": ["--global", "--project", "--role", "--temp", "--ticket"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "prompts show",
        "summary": "print the effective template, unrendered",
        "args": ["role"],
        "flags": ["--ops"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "prompts eject",
        "summary": "copy the built-in template out for editing",
        "args": ["role"],
        "flags": ["--force", "--ops"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "prompts check",
        "summary": "validate overrides and report stale ejections",
        "args": [],
        "flags": ["--ops"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 4],
    },
    {
        "name": "launch",
        "summary": "start an agent on a ticket in its own worktree",
        "args": ["repo", "number"],
        "flags": [
            "--model",
            "--profile",
            "--prompt-file",
            "--role",
            "--root",
            "--runtime",
            "--runtime-config",
            "--title",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 4, 75],
    },
    {
        "name": "resume",
        "summary": "resume the ticket's newest session in a new unit",
        "args": ["repo", "number"],
        "flags": [
            "--message",
            "--model",
            "--profile",
            "--role",
            "--root",
            "--runtime",
        ],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 4, 75],
    },
    {
        "name": "stop",
        "summary": "stop the ticket's live agents",
        "args": ["repo", "number"],
        "flags": ["--root"],
        "access": "write",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 1, 2, 4],
    },
    {
        "name": "tail",
        "summary": "show the ticket's agent activity",
        "args": ["repo", "number"],
        "flags": ["--last", "--role", "--root"],
        "access": "read",
        "supports_json": False,
        "json_schema": None,
        "exit_codes": [0, 4],
    },
    {
        "name": "doctor",
        "summary": (
            "health report for the core's own prerequisites (records the run for the dashboard)"
        ),
        "args": [],
        "flags": ["--json"],
        "access": "write",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 1, 3, 4],
    },
    {
        "name": "verbs",
        "summary": "list every public verb from the manifest",
        "args": [],
        "flags": ["--json"],
        "access": "read",
        "supports_json": True,
        "json_schema": 1,
        "exit_codes": [0, 4],
    },
)


def cmd_verbs(args: argparse.Namespace) -> int:
    """List the manifest: terse lines by default, the document with `--json`.

    The `--json` document carries `schema_version` and the `verbs`
    table as declared above. Errors (only usage) go to stderr with
    exit 4; success prints nothing but the listing on stdout.
    """
    if getattr(args, "json", False):
        doc = {"schema_version": SCHEMA_VERSION, "verbs": list(VERBS)}
        sys.stdout.write(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        return 0
    for entry in VERBS:
        sys.stdout.write(f"{entry['name']}: {entry['summary']}\n")
    return 0


def _verb(args: argparse.Namespace) -> int:
    """The verb as `args -> exit code`, one stderr line and 4 for misuse."""
    try:
        return cmd_verbs(args)
    except (AttributeError, TypeError, ValueError) as err:
        print(f"korapy: {err}", file=sys.stderr)
        return 4


def add_parser(sub) -> None:
    """Register `verbs` on the top-level subparsers."""
    p = sub.add_parser("verbs", help="list every public verb from the manifest")
    p.add_argument("--json", action="store_true", help="print the stable document")
    p.set_defaults(func=_verb)


def run_verb(argv: Sequence[str]) -> int:
    """Parse and run one verb. Returns the exit code."""
    parser = argparse.ArgumentParser(prog="korapy")
    sub = parser.add_subparsers(dest="command", required=True)
    add_parser(sub)
    try:
        args = parser.parse_args(list(argv))
    except SystemExit as err:
        return 0 if err.code == 0 else 4
    return args.func(args)
