"""`korapy snapshot`: one read-only view of the host.

Offline: every reader is faked. No `gh`, no systemd, no network, no
real state dirs.
"""

import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from korapy import cli, projects, registry, resources as R, settings, snapshot

T0 = 1_800_000_000.0
HOST = "host-1"


def entry(
    agent_id,
    state="live",
    project="proj-a",
    repo="repo-a",
    number=1,
    runtime="omp",
    role=None,
    profile=None,
    model="m1",
    note="working",
    age=10,
):
    """One fake registry entry with a last-seen `age` seconds before T0."""
    data = {
        "id": agent_id,
        "runtime": runtime,
        "role": role,
        "profile": profile,
        "ticket": None
        if repo is None
        else {"project": project or "", "repo": repo, "number": number},
        "ticket_source": None if repo is None else "explicit",
        "model": model,
        "parent": None,
        "pid": None,
        "transcript": None,
        "host": HOST,
        "started_at": T0 - 100,
        "last_seen": T0 - age,
        "note": note,
        "ended_at": None if state != "finished" else T0 - 5,
        "outcome": None if state != "finished" else "ok",
        "pr": None,
        "unit_cpu_s": None,
        "unit_cpu_at": None,
    }
    return data


def view(*rows):
    return list(rows)


def quota_view():
    return {
        "now": T0,
        "providers": {
            "provider-a": {
                "state": "ok",
                "windows": {"weekly": {"used_pct": 10.0, "resets_at": None}},
                "read_at": T0,
                "stale": False,
                "mark": None,
                "reader": "fake:provider-a",
                "error": None,
            }
        },
    }


def config(total_cap=4, repo_cap=1, count=True, reserve=1):
    return {
        "admission.total_cap": total_cap,
        "admission.repo_cap": repo_cap,
        "admission.reserve_for_resumes": reserve,
        "registry.count_toward_cap": count,
    }


def usage(path):
    return (1000, 400, 600)


def default_rows():
    return view(
        (entry("a1"), "live"),
        (entry("a2", state="stale", repo="repo-b", number=2, age=700), "stale"),
        (entry("a3", state="finished", repo=None), "finished"),
    )


def doc_limits():
    return R.Limits(
        host={"cpu_m": 8000, "memory_mb": 16000, "pids": 4096},
        roles={
            "worker": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
            "reviewer": {"cpu_m": 500, "memory_mb": 1024, "pids": 50},
        },
        foreign=[],
        gone_s=600.0,
    )


def doc_pressure():
    return R.Pressure(load_per_cpu=0.4, mem_available_pct=55.0, saturated=False)


def resolved_settings(**extra):
    """A real `settings.Resolved` for collectors that read settings objects."""
    values = {
        "admission.total_cap": 4,
        "admission.repo_cap": 1,
        "admission.reserve_for_resumes": 1,
        "agents.unit_prefix": "korapy-agent-",
        "registry.count_toward_cap": True,
        "registry.stale_s": 600,
        "registry.gone_s": 3600,
        "quota.low_pct": 80,
        "drive.max_starts_per_day": 50,
        "resources.gone_s": 600,
    }
    values.update(extra)
    return settings.Resolved(
        values={key: settings.Value(value, "test") for key, value in values.items()},
        resources=None,
    )


def live_listing(rows):
    """`{project: [ids]}` for the live-here ticketed rows, like the real collector.

    Ticketless live rows stay unlisted: without a units listing no
    owner names them, so they hold no share, like a crashed agent.
    """
    live = {}
    for entry, state in rows:
        ticket = entry.get("ticket") if isinstance(entry, dict) else None
        project = ticket.get("project") if isinstance(ticket, dict) else None
        if state == registry.LIVE and entry.get("host", HOST) == HOST and project:
            live.setdefault(project, []).append(entry.get("id"))
    return live


def names_of(rows):
    """The ticket projects named in `rows`: the registered names for the test."""
    names = set()
    for row_entry, _state in rows:
        ticket = row_entry.get("ticket") if isinstance(row_entry, dict) else None
        project = ticket.get("project") if isinstance(ticket, dict) else None
        if isinstance(project, str) and project:
            names.add(project)
    return names


def doc_of(**overrides):
    rows = overrides.pop("registry_view", None)
    if rows is None:
        rows = default_rows()
    resources_view = overrides.pop("resources_view", None)
    if resources_view is None:
        resources_view = (
            rows
            if isinstance(rows, Exception)
            else snapshot.resources_section(
                rows,
                HOST,
                doc_limits(),
                doc_pressure(),
                [],
                lambda scope, name, project=None: None,
                live_by_owner=live_listing(rows),
                project_names=names_of(rows),
            )
        )
    params = {
        "now": T0,
        "host": HOST,
        "registry_view": rows,
        "quota_view": quota_view(),
        "settings": config(),
        "usage_fn": usage,
        "resources_view": resources_view,
        "tickets_view": [],
    }
    params.update(overrides)
    return snapshot.build(**params)


class FullDocument(unittest.TestCase):
    def test_full_document_pins_schema(self):
        from korapy import dashboard, paths

        doc = doc_of()
        state, cache = paths.state_dir(), paths.cache_dir()
        self.assertEqual(doc["fleet_header"].pop("tz_offset_s"), dashboard.local_offset_s(T0))
        self.assertEqual(doc["fleet_header"].pop("now_iso"), dashboard.now_iso(T0))
        self.assertEqual(
            doc,
            {
                "schema_version": 18,
                "fleet_header": {
                    "host": HOST,
                    "now": T0,
                    "agents_live": 1,
                    "agents_stale": 1,
                    "agents_finished": 1,
                },
                "agents": [
                    {
                        "id": "a2",
                        "project": "proj-a",
                        "repo": "repo-b",
                        "number": 2,
                        "runtime": "omp",
                        "role": None,
                        "profile": "default",
                        "model": "m1",
                        "title": None,
                        "state": "stale",
                        "derived": "stalled",
                        "idle_s": 700,
                        "doing": "working",
                        "doing_source": "note",
                        "activity": "working",
                        "command": None,
                        "command_age_s": None,
                        "started_at": T0 - 100,
                        "last_seen": T0 - 700,
                        "note": "working",
                        "typical_s": 1800,
                        "long": False,
                        "status": "lost",
                    },
                    {
                        "id": "a1",
                        "project": "proj-a",
                        "repo": "repo-a",
                        "number": 1,
                        "runtime": "omp",
                        "role": None,
                        "profile": "default",
                        "model": "m1",
                        "title": None,
                        "state": "live",
                        "derived": "working",
                        "idle_s": 10,
                        "doing": "working",
                        "doing_source": "note",
                        "activity": "working",
                        "command": None,
                        "command_age_s": None,
                        "started_at": T0 - 100,
                        "last_seen": T0 - 10,
                        "note": "working",
                        "typical_s": 1800,
                        "long": False,
                        "status": "running",
                    },
                    {
                        "id": "a3",
                        "project": None,
                        "repo": None,
                        "number": None,
                        "runtime": "omp",
                        "role": None,
                        "profile": "default",
                        "model": "m1",
                        "title": None,
                        "state": "finished",
                        "derived": "finished",
                        "idle_s": 10,
                        "doing": "working",
                        "doing_source": "note",
                        "activity": "working",
                        "command": None,
                        "command_age_s": None,
                        "started_at": T0 - 100,
                        "last_seen": T0 - 10,
                        "note": "working",
                        "typical_s": 1800,
                        "long": False,
                        "status": "ended",
                    },
                ],
                "agents_summary": {
                    "by_role": {"unknown": 2},
                    "by_status": {"running": 1, "lost": 1},
                    "long": 0,
                },
                "quota": {
                    "now": T0,
                    "providers": {
                        "provider-a": {
                            "state": "ok",
                            "windows": {
                                "weekly": {
                                    "used_pct": 10.0,
                                    "resets_at": None,
                                    "source": "measured",
                                }
                            },
                            "read_at": T0,
                            "stale": False,
                            "mark": None,
                            "reader": "fake:provider-a",
                            "error": None,
                            "source": "measured",
                            "read_failed": False,
                            "error_trimmed": "none",
                        }
                    },
                },
                "capacity": {
                    "total_cap": 4,
                    "repo_cap": 1,
                    "live": 1,
                    "by_project": {"proj-a": 1},
                    "pending": [],
                },
                "disk": {
                    "paths": [
                        {
                            "path": state,
                            "label": "state",
                            "total": 1000,
                            "used": 400,
                            "free": 600,
                        },
                        {
                            "path": cache,
                            "label": "cache",
                            "total": 1000,
                            "used": 400,
                            "free": 600,
                        },
                    ]
                },
                "drive": {"error": "drive section not collected"},
                "tickets": [],
                "pipeline": {
                    "total": {
                        "queued": 0,
                        "blocked": 0,
                        "working": 0,
                        "in review": 0,
                        "fixing": 0,
                        "shipping": 0,
                        "merged": 0,
                    },
                    "by_project": {},
                },
                "projects": {"error": "projects section not collected"},
                "needs_you": {
                    "items": [
                        {
                            "kind": "agent-lost",
                            "project": "proj-a",
                            "ref": "repo-b#2",
                            "title": "working",
                            "why": "The process is gone and no exit was recorded.",
                            "do": "Resume it, or release the claim.",
                            "since": T0 - 700,
                            "link": "#/a/a2",
                            "url": "",
                        }
                    ],
                    "verdict": {
                        "needs_you": 1,
                        "running": 1,
                        "waiting": 0,
                        "held": 0,
                        "sentence": "1 thing needs you (1 running, 0 waiting, 0 held).",
                    },
                },
                "attention": {
                    "state": "unknown",
                    "needs_decision": "unknown",
                    "ready_to_merge": "unknown",
                    "research": "unknown",
                    "coordinator_handled": "unknown",
                    "doctor_failing": "unknown",
                    "held_attention": "unknown",
                    "merge_refusals": "unknown",
                    "ship_gave_up": "unknown",
                    "ui_reviews": "unknown",
                    "items": "unknown",
                },
                "plan": {
                    "state": "unknown",
                    "next": "unknown",
                    "waits": "unknown",
                    "next_pass_in_s": "unknown",
                    "starts_remaining": "unknown",
                },
                "github": {
                    "buckets": {"rest": None, "graphql": None},
                    "read_at": None,
                    "pacing": {"cooldown_remaining_s": 0.0, "limited": False},
                },
                "holds": {
                    "loop": {
                        "paused": "unknown",
                        "frozen": "unknown",
                        "reason": "unknown",
                        "since": "unknown",
                        "pause_kind": "unknown",
                    },
                    "tickets": "unknown",
                    "area_locks": "unknown",
                },
                "limits": {
                    "verdict": [],
                    "provider": {
                        "so_what": "New starts use provider-a. The tick marks the 90% line where a provider reads low.",
                        "low_pct": 90,
                    },
                    "github": {
                        "so_what": "No reading yet; the first GitHub call records the budget."
                    },
                    "slots": {"so_what": None, "cpu_tick": None, "mem_tick": None},
                    "disk": {"so_what": "The state disk is 40% full."},
                },
                "resources": {
                    "schema_version": 1,
                    "host_budget": {"cpu_m": 8000, "memory_mb": 16000, "pids": 4096},
                    "charged": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
                    "by_project": {"proj-a": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100}},
                    "measured_by_project": {"proj-a": None},
                    "agents": [
                        {
                            "id": "a1",
                            "project": "proj-a",
                            "role": None,
                            "state": "live",
                            "charged": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
                            "measured": None,
                        },
                        {
                            "id": "a2",
                            "project": "proj-a",
                            "role": None,
                            "state": "stale",
                            "charged": {"cpu_m": 0, "memory_mb": 0, "pids": 0},
                            "measured": None,
                        },
                        {
                            "id": "a3",
                            "project": None,
                            "role": None,
                            "state": "finished",
                            "charged": {"cpu_m": 0, "memory_mb": 0, "pids": 0},
                            "measured": None,
                        },
                    ],
                    "pressure": {
                        "load_per_cpu": 0.4,
                        "mem_available_pct": 55.0,
                        "saturated": False,
                        "cpu_some_avg10": None,
                        "memory_some_avg10": None,
                        "ncpu": None,
                        "load_1min": None,
                        "mem_total_mb": None,
                        "mem_available_mb": None,
                    },
                    "notes": [],
                },
            },
        )

    def test_top_level_key_order(self):
        self.assertEqual(
            list(doc_of()),
            [
                "schema_version",
                "fleet_header",
                "agents",
                "agents_summary",
                "quota",
                "capacity",
                "resources",
                "disk",
                "drive",
                "tickets",
                "pipeline",
                "projects",
                "needs_you",
                "attention",
                "plan",
                "github",
                "holds",
                "limits",
            ],
        )

    def test_agent_without_ticket_reads_null(self):
        doc = doc_of(registry_view=view((entry("solo", repo=None), "live")))
        self.assertEqual(
            doc["agents"],
            [
                {
                    "id": "solo",
                    "project": None,
                    "repo": None,
                    "number": None,
                    "runtime": "omp",
                    "role": None,
                    "profile": "default",
                    "model": "m1",
                    "title": None,
                    "state": "live",
                    "derived": "working",
                    "idle_s": 10,
                    "doing": "working",
                    "doing_source": "note",
                    "activity": "working",
                    "command": None,
                    "command_age_s": None,
                    "started_at": T0 - 100,
                    "last_seen": T0 - 10,
                    "note": "working",
                    "typical_s": None,
                    "long": False,
                    "status": "running",
                }
            ],
        )
        self.assertEqual(doc["capacity"]["live"], 0)
        self.assertEqual(doc["capacity"]["by_project"], {})

    def test_schema_five_carries_the_host_facts(self):
        made = snapshot.resources_section(
            view((entry("a1"), "live")),
            HOST,
            doc_limits(),
            R.Pressure(
                load_per_cpu=0.4,
                mem_available_pct=55.0,
                saturated=False,
                ncpu=4,
                load_1min=1.6,
                mem_total_mb=7812.5,
                mem_available_mb=4296.9,
            ),
            [],
            lambda scope, name, project=None: None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        doc = doc_of(
            registry_view=view((entry("a1"), "live")),
            resources_view=made,
            drive_view={"last_exit": 0},
        )
        self.assertEqual(doc["schema_version"], 18)
        self.assertEqual(
            doc["resources"]["pressure"],
            {
                "load_per_cpu": 0.4,
                "mem_available_pct": 55.0,
                "saturated": False,
                "cpu_some_avg10": None,
                "memory_some_avg10": None,
                "ncpu": 4,
                "load_1min": 1.6,
                "mem_total_mb": 7812.5,
                "mem_available_mb": 4296.9,
            },
        )

    def test_stale_and_finished_free_the_slot(self):
        doc = doc_of(
            registry_view=view(
                (entry("s1", state="stale", age=700), "stale"),
                (entry("f1", state="finished"), "finished"),
            )
        )
        header = doc["fleet_header"]
        self.assertEqual(
            (header["agents_live"], header["agents_stale"], header["agents_finished"]), (0, 1, 1)
        )
        self.assertEqual(doc["capacity"]["live"], 0)

    def test_two_projects_sorted_by_project_repo_number_id(self):
        rows = view(
            (entry("b2", project="proj-b", repo="repo-a", number=2), "live"),
            (entry("a1", project="proj-a", repo="repo-b", number=1), "live"),
            (entry("b1", project="proj-b", repo="repo-a", number=1), "live"),
            (entry("zz", repo=None), "live"),
        )
        doc = doc_of(registry_view=rows)
        self.assertEqual([row["id"] for row in doc["agents"]], ["zz", "a1", "b1", "b2"])
        self.assertEqual(doc["capacity"]["by_project"], {"proj-a": 1, "proj-b": 2})
        self.assertEqual(doc["capacity"]["live"], 3)

    def test_missing_fields_read_null_never_absent(self):
        doc = doc_of(registry_view=view(({"id": "bare"}, "live")))
        self.assertEqual(
            doc["agents"][0],
            {
                "id": "bare",
                "project": None,
                "repo": None,
                "number": None,
                "runtime": None,
                "role": None,
                "profile": "default",
                "model": None,
                "title": None,
                "state": "live",
                "derived": "idle",
                "idle_s": "unknown",
                "doing": "unknown",
                "doing_source": "unknown",
                "activity": "unknown",
                "command": None,
                "command_age_s": None,
                "started_at": None,
                "last_seen": None,
                "note": None,
                "typical_s": None,
                "long": False,
                "status": "running",
            },
        )

    def test_reviewer_and_worker_roles_show_in_rows(self):
        doc = doc_of(
            registry_view=view(
                (entry("w1", role="worker"), "live"),
                (entry("r1", role="reviewer", repo="repo-b", number=2), "live"),
            )
        )
        roles = {row["id"]: row["role"] for row in doc["agents"]}
        self.assertEqual(roles, {"w1": "worker", "r1": "reviewer"})

    def test_recorded_profile_shows_in_rows(self):
        doc = doc_of(
            registry_view=view(
                (entry("p1", profile="fast"), "live"),
                (entry("p2"), "live"),
            )
        )
        by_id = {row["id"]: row["profile"] for row in doc["agents"]}
        self.assertEqual(by_id, {"p1": "fast", "p2": "default"})

    def test_entry_without_a_profile_key_reads_default(self):
        naked = entry("p3")
        del naked["profile"]
        doc = doc_of(registry_view=view((naked, "live")))
        self.assertEqual(doc["agents"][0]["profile"], "default")


class ShipGiveUpRows(unittest.TestCase):
    """Gave-up ships page in attention with tests, log and retry verdict."""

    BRANCH = "fix/2330-the-ship-gate-fails-tmux-smoke-tests"

    def view(self, age_s):
        return {
            self.BRANCH: {
                "branch": self.BRANCH,
                "ticket": 2330,
                "failed_tests": ["tests.test_m.C.test_b"],
                "log": "/tmp/ship.log",
                "first_seen": T0 - age_s,
                "last_seen": T0 - age_s,
                "count": 1,
            }
        }

    def test_a_gave_up_ship_lists_with_tests_log_and_verdict(self):
        doc = doc_of(
            shipgate_view=self.view(7200),
            ship_cooldown_s=1800,
            ship_max_load_factor=1.2,
        )
        (row,) = doc["attention"]["ship_gave_up"]
        self.assertEqual(row["ref"], self.BRANCH)
        self.assertEqual(row["ticket"], 2330)
        self.assertEqual(row["failed_tests"], ["tests.test_m.C.test_b"])
        self.assertEqual(row["log"], "/tmp/ship.log")
        self.assertTrue(row["retry_due"])

    def test_a_fresh_give_up_waits_out_the_cooldown(self):
        doc = doc_of(
            shipgate_view=self.view(100),
            ship_cooldown_s=1800,
            ship_max_load_factor=1.2,
        )
        (row,) = doc["attention"]["ship_gave_up"]
        self.assertFalse(row["retry_due"])

    def test_unreadable_threshold_leaves_the_verdict_unknown(self):
        doc = doc_of(
            shipgate_view=self.view(7200),
            ship_cooldown_s=1800,
        )
        (row,) = doc["attention"]["ship_gave_up"]
        self.assertIsNone(row["retry_due"])

    def test_no_record_reads_unknown(self):
        doc = doc_of()
        self.assertEqual(doc["attention"]["ship_gave_up"], "unknown")


class SchemaThirteenFields(unittest.TestCase):
    """Ticket 1542: starter, activity phrase, long-runner verdict, summary."""

    def test_recorded_starters_show_for_every_role_and_status(self):
        rows = view(
            (dict(entry("w1", role="worker"), started_by="loop"), "live"),
            (
                dict(
                    entry("r1", role="reviewer", repo="repo-b", number=2),
                    started_by="coordinator",
                ),
                "stale",
            ),
            (
                dict(entry("f1", state="finished", repo=None), started_by="hand"),
                "finished",
            ),
        )
        by_id = {row["id"]: row for row in doc_of(registry_view=rows)["agents"]}
        self.assertEqual(by_id["w1"]["started_by"], "loop")
        self.assertEqual(by_id["r1"]["started_by"], "coordinator")
        self.assertEqual(by_id["f1"]["started_by"], "hand")

    def test_an_old_entry_without_a_starter_omits_the_key(self):
        naked = entry("old")
        self.assertNotIn("started_by", naked)
        (row,) = doc_of(registry_view=view((naked, "live")))["agents"]
        self.assertNotIn("started_by", row)
        for value in ("?", "", "unknown", "person"):
            with self.subTest(value=value):
                self.assertNotIn(value, set(row.values()))

    def test_an_unknown_recorded_starter_is_never_sent(self):
        (row,) = doc_of(registry_view=view((dict(entry("x1"), started_by="person"), "live")))[
            "agents"
        ]
        self.assertNotIn("started_by", row)

    def test_activity_cleans_the_doing_line(self):
        (row,) = doc_of(
            registry_view=view(
                (entry("w1", note="pytest /users/someone/proj/tests/test_x.py -x"), "live")
            )
        )["agents"]
        self.assertEqual(row["doing"], "pytest /users/someone/proj/tests/test_x.py -x")
        self.assertEqual(row["activity"], "pytest test_x.py -x")
        self.assertNotIn("/users/", row["activity"])

    def ended(self, agent_id, duration, project="proj-a", role="worker", ended_at=T0):
        return dict(
            entry(agent_id, state="finished", project=project, role=role),
            started_at=ended_at - duration,
            last_seen=ended_at,
            ended_at=ended_at,
        )

    def test_long_runner_reads_the_registry_histories(self):
        history = [
            (self.ended(f"old-{i}", 3600.0, ended_at=T0 - 3600 + i), "finished") for i in range(12)
        ]
        long = dict(entry("w1", role="worker"), started_at=T0 - 8000, last_seen=T0 - 10)
        short = dict(entry("w2", role="worker"), started_at=T0 - 100, last_seen=T0 - 10)
        doc = doc_of(registry_view=view(*history, (long, "live"), (short, "live")))
        by_id = {row["id"]: row for row in doc["agents"]}
        self.assertEqual(by_id["w1"]["typical_s"], 7200.0)
        self.assertTrue(by_id["w1"]["long"])
        self.assertEqual(by_id["w2"]["typical_s"], 7200.0)
        self.assertFalse(by_id["w2"]["long"])

    def test_no_history_reads_the_unit_limit(self):
        live = dict(
            entry("w1", role="worker"),
            started_at=T0 - 9000,
            last_seen=T0 - 10,
            max_time_s=10800,
        )
        (row,) = doc_of(registry_view=view((live, "live")))["agents"]
        self.assertIsNone(row["typical_s"])
        self.assertTrue(row["long"])
        naked = dict(entry("w2", role="worker"), started_at=T0 - 9000, last_seen=T0 - 10)
        (row,) = doc_of(registry_view=view((naked, "live")))["agents"]
        self.assertIsNone(row["typical_s"])
        self.assertFalse(row["long"])

    def test_only_live_rows_ever_read_long(self):
        history = [
            (self.ended(f"old-{i}", 3600.0, ended_at=T0 - 3600 + i), "finished") for i in range(12)
        ]
        ended = dict(
            entry("e1", state="finished", role="worker"),
            started_at=T0 - 8000,
            last_seen=T0 - 5,
            ended_at=T0 - 5,
        )
        failed = dict(
            entry("f1", state="finished", role="worker"),
            started_at=T0 - 8000,
            last_seen=T0 - 5,
            ended_at=T0 - 5,
            outcome="failed",
        )
        lost = dict(
            entry("s1", role="worker", age=700),
            started_at=T0 - 8000,
            last_seen=T0 - 700,
        )
        live = dict(entry("w1", role="worker"), started_at=T0 - 8000, last_seen=T0 - 10)
        doc = doc_of(
            registry_view=view(
                *history,
                (ended, "finished"),
                (failed, "finished"),
                (lost, "stale"),
                (live, "live"),
            )
        )
        by_id = {row["id"]: row for row in doc["agents"]}
        self.assertEqual(by_id["e1"]["status"], "ended")
        self.assertEqual(by_id["f1"]["status"], "failed")
        self.assertEqual(by_id["s1"]["status"], "lost")
        self.assertTrue(by_id["w1"]["long"])
        self.assertFalse(by_id["e1"]["long"])
        self.assertFalse(by_id["f1"]["long"])
        self.assertFalse(by_id["s1"]["long"])
        self.assertEqual(doc["agents_summary"]["long"], 1)

    def test_summary_counts_roles_and_statuses_once(self):
        doc = doc_of(
            registry_view=view(
                (entry("w1", role="worker"), "live"),
                (entry("w2", role="worker", age=700), "stale"),
                (entry("r1", role="reviewer", repo="repo-b", number=2), "live"),
                (entry("f1", state="finished", repo=None), "finished"),
            )
        )
        self.assertEqual(
            doc["agents_summary"],
            {
                "by_role": {"worker": 2, "reviewer": 1},
                "by_status": {"running": 2, "lost": 1},
                "long": 0,
            },
        )

    def test_broken_registry_mirrors_the_error_into_the_summary(self):
        doc = doc_of(registry_view=ValueError("registry gone"))
        self.assertEqual(doc["agents"], {"error": "registry gone"})
        self.assertEqual(doc["agents_summary"], {"error": "registry gone"})

    def test_human_view_prints_activity_never_raw_doing(self):
        doc = {
            "agents": [
                {
                    "id": "w1",
                    "runtime": "omp",
                    "role": "worker",
                    "state": "live",
                    "derived": "working",
                    "project": "proj-a",
                    "repo": "repo-a",
                    "number": 1,
                    "doing": "pytest /users/someone/proj/tests/test_x.py -x",
                    "activity": "pytest test_x.py -x",
                    "note": None,
                }
            ],
            "fleet_header": {
                "host": HOST,
                "now": T0,
                "agents_live": 1,
                "agents_stale": 0,
                "agents_finished": 0,
            },
        }
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            snapshot._show(doc)
        text = out.getvalue()
        self.assertIn("pytest test_x.py -x", text)
        self.assertNotIn("/users/", text)


class EndedRunsHistory(unittest.TestCase):
    """Ticket 1542: `_ended_runs` reads only provable durations, oldest first."""

    def ended(self, agent_id, started, ended_at, project="proj-a", role="worker"):
        data = dict(entry(agent_id, state="finished", project=project, role=role))
        data["started_at"] = started
        data["last_seen"] = ended_at
        data["ended_at"] = ended_at
        return (data, "finished")

    def test_well_formed_runs_read_oldest_first(self):
        rows = view(
            self.ended("new", T0 - 200, T0 - 100),
            self.ended("old", T0 - 400, T0 - 300),
        )
        self.assertEqual(
            snapshot._ended_runs(rows),
            [
                ("proj-a", "worker", 100.0, T0 - 300),
                ("proj-a", "worker", 100.0, T0 - 100),
            ],
        )

    def test_sixty_runs_keep_only_the_fifty_newest_oldest_first(self):
        rows = view(*[self.ended(f"a{i}", T0 - 600 + i - 60, T0 - 600 + i) for i in range(60)])
        self.assertEqual(
            snapshot._ended_runs(rows),
            [("proj-a", "worker", 60.0, T0 - 600 + i) for i in range(10, 60)],
        )

    def test_a_busy_group_never_evicts_a_quiet_one(self):
        rows = view(
            *(
                [
                    self.ended(f"a{i}", T0 - 600 + i - 60, T0 - 600 + i, role="reviewer")
                    for i in range(5)
                ]
                + [
                    self.ended(f"b{i}", T0 - 600 + i - 60, T0 - 600 + i, project="proj-b")
                    for i in range(60)
                ]
            )
        )
        self.assertEqual(
            snapshot._ended_runs(rows),
            [("proj-a", "reviewer", 60.0, T0 - 600 + i) for i in range(5)]
            + [("proj-b", "worker", 60.0, T0 - 600 + i) for i in range(10, 60)],
        )

    def test_defensive_branches_drop_unprovable_runs(self):
        naked = dict(entry("naked", state="finished"))
        del naked["started_at"]
        del naked["ended_at"]
        rows = view(
            self.ended("good", T0 - 100, T0 - 40),
            ("not-a-dict", "finished"),
            (
                dict(entry("bools", state="finished"), started_at=True, ended_at=T0),
                "finished",
            ),
            (
                dict(
                    entry("unbounded", state="finished"),
                    started_at=T0 - 100,
                    ended_at=float("inf"),
                ),
                "finished",
            ),
            (
                dict(entry("words", state="finished"), started_at="then", ended_at=T0),
                "finished",
            ),
            (self.ended("backwards", T0 - 10, T0 - 100), "finished"),
            (self.ended("instant", T0 - 10, T0 - 10), "finished"),
            (naked, "finished"),
        )
        self.assertEqual(snapshot._ended_runs(rows), [("proj-a", "worker", 60.0, T0 - 40)])


class SectionErrors(unittest.TestCase):
    def test_broken_section_isolated_from_rest(self):
        doc = doc_of(quota_view=ValueError("ledger gone"))
        self.assertEqual(doc["quota"], {"error": "ledger gone"})
        self.assertIsInstance(doc["agents"], list)
        self.assertIn("live", doc["capacity"])
        self.assertIn("paths", doc["disk"])

    def test_broken_registry_breaks_dependents_only(self):
        doc = doc_of(registry_view=OSError("agents dir gone"))
        self.assertEqual(doc["agents"], {"error": "agents dir gone"})
        self.assertEqual(doc["fleet_header"], {"error": "agents dir gone"})
        self.assertEqual(doc["capacity"], {"error": "agents dir gone"})
        self.assertEqual(doc["resources"], {"error": "agents dir gone"})
        self.assertIn("paths", doc["disk"])
        self.assertIn("providers", doc["quota"])

    def test_missing_resources_view_is_its_own_error(self):
        doc = snapshot.build(T0, HOST, default_rows(), quota_view(), config(), usage)
        self.assertEqual(doc["resources"], {"error": "resources section not collected"})
        self.assertIsInstance(doc["agents"], list)

    def test_unreadable_disk_path_reports_path_error(self):
        def fail(path):
            raise OSError(f"cannot read {path}")

        doc = doc_of(usage_fn=fail)
        for item in doc["disk"]["paths"]:
            self.assertEqual(set(item), {"path", "label", "error"})
        self.assertEqual(
            sorted(item["label"] for item in doc["disk"]["paths"]),
            ["cache", "state"],
        )
        self.assertIsInstance(doc["agents"], list)

    def test_count_toward_cap_off_frees_every_slot(self):
        rows = view((entry("a1"), "live"))
        doc = doc_of(registry_view=rows, settings=config(count=False))
        self.assertEqual(doc["capacity"]["live"], 0)
        self.assertEqual(doc["capacity"]["by_project"], {})

    def test_quiet_bound_rides_the_header_when_given(self):
        doc = doc_of(stale_s=900)
        self.assertEqual(doc["fleet_header"]["stale_s"], 900)

    def test_quiet_bound_key_is_absent_by_default(self):
        doc = doc_of()
        self.assertNotIn("stale_s", doc["fleet_header"])

    def test_ops_root_rides_the_header_when_given(self):
        doc = doc_of(ops_root="/srv/ops")
        self.assertEqual(doc["fleet_header"]["ops_root"], "/srv/ops")

    def test_ops_root_key_is_absent_by_default(self):
        doc = doc_of()
        self.assertNotIn("ops_root", doc["fleet_header"])

    def test_ops_root_never_lands_on_an_errored_header(self):
        doc = doc_of(registry_view=OSError("agents dir gone"), ops_root="/srv/ops")
        self.assertEqual(doc["fleet_header"], {"error": "agents dir gone"})

    def test_unusable_quiet_bound_stamps_and_reads_the_registry_default(self):
        rows = view((entry("q1", age=700), "live"))
        doc = doc_of(registry_view=rows, stale_s="soon")
        self.assertEqual(doc["fleet_header"]["stale_s"], registry.default_config()["stale_s"])
        self.assertEqual(doc["agents"][0]["status"], "quiet")

    def test_non_finite_quiet_bound_stamps_and_reads_the_registry_default(self):
        default = registry.default_config()["stale_s"]
        for bound in (float("inf"), float("nan")):
            with self.subTest(bound=bound):
                rows = view((entry("q1", age=700), "live"))
                doc = doc_of(registry_view=rows, stale_s=bound)
                self.assertEqual(doc["fleet_header"]["stale_s"], default)
                self.assertEqual(doc["agents"][0]["status"], "quiet")

    def test_non_finite_bound_judges_the_command_on_the_registry_default(self):
        default = registry.default_config()["stale_s"]
        procs = [{"pid": 1, "age_s": 2000, "cpu_s": 300.0, "argv": ["make", "check"]}]
        for bound in (float("inf"), float("nan")):
            with self.subTest(bound=bound):
                self.assertEqual(snapshot._quiet_after_s(bound), default)
                self.assertIsNone(
                    registry.busy_command(
                        procs, 900, prev=(100.0, T0 - 2 * default), now=T0, stale_s=bound
                    )
                )


class DefaultTranscriptAges(unittest.TestCase):
    """Ticket 2313: the transcript-age join wires registry rows to mtimes."""

    def join(self, rows, times, **overrides):
        params = {"registry_view": rows, "now": T0, "host": HOST}
        params.update(overrides)
        calls = []

        def fake(repo, number, role=None):
            calls.append((repo, number, role))
            if (repo, number) == ("bad", 1):
                raise OSError("unreadable session")
            return times.get((repo, number))

        with mock.patch("korapy.peek.latest_transcript_at", side_effect=fake):
            return snapshot.default_transcript_ages(**params), calls

    def test_live_and_stale_rows_join_by_agent_id(self):
        rows = view(
            (entry("s1", repo="app", number=7, age=10), "live"),
            (entry("s2", repo="app", number=8, age=700), "stale"),
        )
        got, _calls = self.join(rows, {("app", 7): T0 - 10, ("app", 8): T0 - 20})
        self.assertEqual(got, {"s1": 10.0, "s2": 20.0})

    def test_finished_foreign_and_ticketless_rows_stay_absent(self):
        foreign = entry("f2", repo="app", number=8, age=700)
        foreign["host"] = "host-2"
        rows = view(
            (entry("f1", state="finished", repo="app", number=7, age=700), "finished"),
            (foreign, "stale"),
            (entry("f3", repo=None, age=700), "stale"),
        )
        got, calls = self.join(rows, {("app", 7): T0 - 10, ("app", 8): T0 - 10})
        self.assertEqual(got, {})
        self.assertEqual(calls, [])

    def test_role_skew_and_bad_sessions(self):
        rows = view(
            (entry("r1", repo="app", number=7, age=700, role="reviewer"), "stale"),
            (entry("r2", repo="app", number=8, age=700), "stale"),
            (entry("r3", repo="bad", number=1, age=700), "stale"),
        )
        got, calls = self.join(rows, {("app", 7): T0 + 30, ("app", 8): T0 - 10})
        self.assertEqual(got, {"r1": 0.0, "r2": 10.0})
        self.assertIn(("app", 7, "reviewer"), calls)

    def test_registry_row_wins_over_unit_ticket(self):
        rows = view((entry("u1", repo="app", number=7, age=10), "live"))
        got, calls = self.join(
            rows,
            {("app", 7): T0 - 10, ("other", 9): T0 - 50},
            unit_tickets={
                "u1": {"repo": "other", "number": 9},
                "u2": {"repo": "other", "number": 9},
            },
        )
        self.assertEqual(got, {"u1": 10.0, "u2": 50.0})
        self.assertIn(("other", 9, None), calls)


class AgentStatusRow(unittest.TestCase):
    """Every agent row carries the one server-decided status word."""

    def test_every_agent_row_carries_a_valid_status(self):
        doc = doc_of()
        self.assertTrue(doc["agents"], "needs agent rows")
        for row in doc["agents"]:
            self.assertIn(row["status"], ("running", "quiet", "lost", "failed", "ended"), row["id"])

    def test_status_follows_state_derived_idle_and_command(self):
        doc = doc_of()
        by_id = {row["id"]: row for row in doc["agents"]}
        self.assertEqual(by_id["a1"]["status"], "running")
        self.assertEqual(by_id["a2"]["status"], "lost")
        self.assertEqual(by_id["a3"]["status"], "ended")

    def test_silent_live_row_past_the_bound_reads_quiet(self):
        rows = view((entry("q1", age=700), "live"))
        doc = doc_of(registry_view=rows)
        self.assertEqual(doc["agents"][0]["status"], "quiet")

    def test_quiet_bound_tunes_the_status_word(self):
        rows = view((entry("q1", age=700), "live"))
        doc = doc_of(registry_view=rows, stale_s=900)
        self.assertEqual(doc["agents"][0]["status"], "running")

    def test_stale_row_with_fresh_transcript_reads_running(self):
        """Ticket 2309: a stale heartbeat with fresh output runs."""
        rows = view((entry("s1", repo="app", number=7, age=700), "stale"))
        doc = doc_of(
            registry_view=rows,
            unit_trees={"s1": {"alive": True, "procs": []}},
            transcript_ages={"s1": 10},
        )
        self.assertEqual(doc["agents"][0]["status"], "running")

    def test_stale_row_with_old_transcript_stays_quiet(self):
        """Ticket 2309: a stale heartbeat with old output stays quiet."""
        rows = view((entry("s1", repo="app", number=7, age=700), "stale"))
        doc = doc_of(
            registry_view=rows,
            unit_trees={"s1": {"alive": True, "procs": []}},
            transcript_ages={"s1": 900},
        )
        self.assertEqual(doc["agents"][0]["status"], "quiet")


class LiveUnitsJoinAgents(unittest.TestCase):
    """Ticket 1977: live units without a registry entry still list, as quiet.

    The registry only knows agents that reported; the manager knows
    every live unit. The snapshot joins the two, so the fleet never
    undercounts: a running unit with no fresh heartbeat reads quiet
    with unknown idle (no heartbeat, nothing to time), never omitted
    and never live, while a dead unit still reads lost.
    """

    U7 = "prefix-app-7"
    U8_OLD = "prefix-app-8-r1"
    U8_NEW = "prefix-app-8-r2"
    U8_NEWER = "prefix-app-8-r3"
    U9 = "prefix-app-9"

    def tickets(self):
        return {
            self.U7: {"project": "proj-a", "repo": "app", "number": 7},
            self.U8_NEW: {"project": "proj-a", "repo": "app", "number": 8},
            self.U8_NEWER: {"project": "proj-a", "repo": "app", "number": 8},
            self.U9: {"project": "proj-a", "repo": "app", "number": 9},
        }

    def rows(self):
        return view(
            (entry(self.U7, repo="app", number=7, age=10), "live"),
            (entry(self.U8_OLD, repo="app", number=8, state="finished"), "finished"),
        )

    def doc(self, **overrides):
        params = {"registry_view": self.rows(), "unit_tickets": self.tickets()}
        params.update(overrides)
        return doc_of(**params)

    def live_status_of(self, doc, repo, number):
        words = sorted(
            row["status"]
            for row in doc["agents"]
            if (row["repo"], row["number"]) == (repo, number) and row["state"] != "finished"
        )
        self.assertTrue(words, (repo, number, doc["agents"]))
        return words

    def test_every_live_unit_lists_with_the_right_state(self):
        doc = self.doc()
        self.assertEqual(self.live_status_of(doc, "app", 7), ["running"])
        self.assertEqual(self.live_status_of(doc, "app", 8), ["quiet", "quiet"])
        self.assertEqual(self.live_status_of(doc, "app", 9), ["quiet"])

    def test_two_live_units_on_one_ticket_list_twice(self):
        doc = self.doc()
        rows = [row["id"] for row in doc["agents"] if row["id"] in (self.U8_NEW, self.U8_NEWER)]
        self.assertEqual(rows, [self.U8_NEW, self.U8_NEWER])
        self.assertEqual(self.live_status_of(doc, "app", 8), ["quiet", "quiet"])

    def test_live_plus_quiet_covers_every_unit(self):
        doc = self.doc()
        words = [row["status"] for row in doc["agents"]]
        self.assertEqual(words.count("running") + words.count("quiet"), 4)
        self.assertEqual(doc["agents_summary"]["by_status"], {"running": 1, "quiet": 3})

    def test_the_finished_round_stays_listed_behind_the_quiet_one(self):
        doc = self.doc()
        ended = [
            row["id"]
            for row in doc["agents"]
            if (row["repo"], row["number"]) == ("app", 8) and row["status"] == "ended"
        ]
        self.assertEqual(ended, [self.U8_OLD])

    def test_a_covered_unit_lists_only_once(self):
        doc = self.doc()
        self.assertEqual([row["id"] for row in doc["agents"]].count(self.U7), 1)

    def test_a_foreign_entry_never_covers_a_local_live_unit(self):
        """Ticket 1982: unit names are host-local, so coverage is too.

        A foreign entry with the same unit name must not suppress the
        local quiet row, or the fleet undercounts its own live worker.
        """
        found = entry(self.U9, repo="app", number=9, age=700)
        found["host"] = "other-host"
        rows = view((found, "stale"))
        doc = doc_of(
            registry_view=rows,
            unit_tickets={self.U9: {"project": "proj-a", "repo": "app", "number": 9}},
        )
        same_name = [row for row in doc["agents"] if row["id"] == self.U9]
        self.assertEqual(len(same_name), 2)
        self.assertEqual(sorted(row["status"] for row in same_name), ["lost", "quiet"])

    def test_the_quiet_round_carries_its_ticket(self):
        doc = self.doc()
        rows = [row for row in doc["agents"] if row["id"] == self.U9]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            (rows[0]["project"], rows[0]["repo"], rows[0]["number"]), ("proj-a", "app", 9)
        )

    def test_a_synthesized_quiet_row_carries_unknown_timing(self):
        """Ticket 1982: a never-registered unit has no heartbeat to time.

        The synthesized row reads quiet with unknown idle and doing,
        recorded as intended rather than threaded from anywhere.
        """
        doc = self.doc()
        rows = [row for row in doc["agents"] if row["id"] == self.U9]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "quiet")
        self.assertEqual(rows[0]["idle_s"], "unknown")
        self.assertEqual(rows[0]["doing"], "unknown")

    def test_no_units_means_no_syntheses(self):
        doc = doc_of(registry_view=self.rows())
        self.assertEqual(
            {(row["repo"], row["number"]) for row in doc["agents"]}, {("app", 7), ("app", 8)}
        )

    def test_a_stale_entry_with_a_live_unit_reads_quiet(self):
        rows = view((entry("s1", repo="app", number=7, age=700), "stale"))
        doc = doc_of(
            registry_view=rows,
            unit_trees={"s1": {"alive": True, "procs": []}},
        )
        self.assertEqual(doc["agents"][0]["status"], "quiet")

    def test_a_stale_entry_without_a_known_unit_stays_lost(self):
        rows = view((entry("s1", repo="app", number=7, age=700), "stale"))
        doc = doc_of(registry_view=rows, unit_trees={})
        self.assertEqual(doc["agents"][0]["status"], "lost")

    def test_a_foreign_entry_never_borrows_the_local_tree(self):
        found = entry("f1", repo="app", number=7, age=700)
        found["host"] = "other-host"
        rows = view((found, "stale"))
        doc = doc_of(registry_view=rows, unit_trees={"f1": {"alive": True, "procs": []}})
        self.assertEqual(doc["agents"][0]["status"], "lost")

    def test_unit_tickets_join_skips_what_they_cannot_prove(self):
        from types import SimpleNamespace

        registered = [SimpleNamespace(name="proj-a", unit_prefix="prefix-")]
        listing = {
            "proj-a": ["prefix-app-7", "prefix-app-7-r2", "other-agent-x"],
            "unknown": ["prefix-app-9"],
        }
        self.assertEqual(
            snapshot.default_live_unit_tickets(registered, listing),
            {
                "prefix-app-7": {"project": "proj-a", "repo": "app", "number": 7},
                "prefix-app-7-r2": {"project": "proj-a", "repo": "app", "number": 7},
            },
        )
        self.assertEqual(snapshot.default_live_unit_tickets([], listing), {})
        self.assertEqual(snapshot.default_live_unit_tickets(registered, None), {})


class ProjectsSection(unittest.TestCase):
    def test_projects_section_lists_modes(self):
        rows = [
            {"name": "proj-a", "mode": "labels"},
            {"name": "proj-b", "mode": "board"},
            {"name": "proj-c", "mode": None},
        ]
        self.assertEqual(doc_of(projects_view=rows)["projects"], rows)

    def test_projects_section_error_body_on_failure(self):
        doc = doc_of(projects_view=ValueError("registry gone"))
        self.assertEqual(doc["projects"], {"error": "registry gone"})
        self.assertIsInstance(doc["agents"], list)


class DriveBranchReadings(unittest.TestCase):
    """The drive section carries the journaled branch readings.

    Ticket 2307: the per-repo default-branch words (green/red/
    unreadable/unknown/running) ride the drive section verbatim so
    the TUI status bar can show the segment without a new section.
    """

    def test_drive_section_carries_branch_readings(self):
        readings = {"acme/app": "red", "acme/other": "green"}
        doc = doc_of(drive_view={"last_exit": 0, "branch_readings": readings})
        self.assertEqual(doc["drive"]["branch_readings"], readings)

    def test_drive_section_without_readings_has_no_branch_field(self):
        doc = doc_of(drive_view={"last_exit": 0})
        self.assertNotIn("branch_readings", doc["drive"])


class HoldsAreaErrors(unittest.TestCase):
    def test_an_errored_project_lists_its_message_outside_the_prefixes(self):
        message = "drive.area_caps sets limits without drive.area_prefix"
        project = mock.Mock()
        project.name = "blue"
        project.root = "/tmp/ops"
        self.enterContext(mock.patch("korapy.projects.load_all", return_value=[project]))
        self.enterContext(
            mock.patch("korapy.repomaps.area_configs_for", return_value=({}, {"blue": message}))
        )
        view = snapshot.collect_holds_view({}, {})
        self.assertEqual(view["project_area_errors"], {"blue": message})
        assert isinstance(view["project_prefix"], dict)
        self.assertNotIn("blue", view["project_prefix"])

    def test_resolving_projects_read_no_area_errors(self):
        project = mock.Mock()
        project.name = "blue"
        project.root = "/tmp/ops"
        self.enterContext(mock.patch("korapy.projects.load_all", return_value=[project]))
        self.enterContext(
            mock.patch(
                "korapy.repomaps.area_configs_for",
                return_value=({"blue": ("area:", True, False, 1, {})}, {}),
            )
        )
        view = snapshot.collect_holds_view({}, {})
        self.assertEqual(view["project_area_errors"], {})
        self.assertEqual(view["project_prefix"], {"blue": "area:"})


class PipelineSection(unittest.TestCase):
    """Ticket 1402: the snapshot carries the pipeline counts.

    `pipeline` is one object computed once on the server from the
    tickets rows; the web dashboard and the terminal read this field
    instead of counting rows themselves.
    """

    def test_pipeline_counts_ride_the_snapshot(self):
        doc = doc_of(
            tickets_view=[
                {"stage": "queued", "project": "proj-a"},
                {"stage": "working", "project": "proj-a"},
                {"stage": "merged", "project": "proj-b"},
            ]
        )
        self.assertEqual(
            doc["pipeline"],
            {
                "total": {
                    "queued": 1,
                    "blocked": 0,
                    "working": 1,
                    "in review": 0,
                    "fixing": 0,
                    "shipping": 0,
                    "merged": 1,
                },
                "by_project": {
                    "proj-a": {
                        "queued": 1,
                        "blocked": 0,
                        "working": 1,
                        "in review": 0,
                        "fixing": 0,
                        "shipping": 0,
                        "merged": 0,
                    },
                    "proj-b": {
                        "queued": 0,
                        "blocked": 0,
                        "working": 0,
                        "in review": 0,
                        "fixing": 0,
                        "shipping": 0,
                        "merged": 1,
                    },
                },
            },
        )

    def test_pipeline_mirrors_a_broken_tickets_section(self):
        doc = doc_of(tickets_view=ValueError("store gone"))
        self.assertEqual(doc["tickets"], {"error": "store gone"})
        self.assertEqual(doc["pipeline"], {"error": "store gone"})

    def test_pipeline_errors_when_tickets_were_never_collected(self):
        doc = doc_of(tickets_view=None)
        self.assertEqual(doc["tickets"], {"error": "tickets section not collected"})
        self.assertEqual(doc["pipeline"], {"error": "tickets section not collected"})


class CapacityShares(unittest.TestCase):
    """Ticket 793: the capacity section carries the fleet shares.

    `project_shares` rides the snapshot from the registry so the
    dashboard names each project's configured and effective share
    beside its live agents. Without registrations the key stays
    absent, so older collectors keep their shape.
    """

    def shares(self):
        return [
            {
                "name": "project-a",
                "weight": 80,
                "configured": 80.0,
                "effective": 100.0,
                "ceiling": 3,
            },
            {
                "name": "project-b",
                "weight": 20,
                "configured": 20.0,
                "effective": 0.0,
                "ceiling": 0,
            },
        ]

    def test_shares_ride_the_capacity_section(self):
        doc = doc_of(project_shares=self.shares())
        self.assertEqual(doc["capacity"]["shares"], self.shares())
        self.assertIn("by_project", doc["capacity"])

    def test_no_shares_means_no_key(self):
        doc = doc_of()
        self.assertNotIn("shares", doc["capacity"])

    def test_an_empty_registry_collects_no_shares(self):
        with (
            mock.patch("korapy.snapshot._settings_root", return_value=None),
            mock.patch("korapy.settings.load", return_value=resolved_settings()),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.registry.config", return_value=registry.default_config()),
            mock.patch("korapy.registry.visible", return_value=default_rows()),
            mock.patch("korapy.accounts.providers", return_value=[]),
            mock.patch("korapy.quota_ledger.load", return_value={}),
            mock.patch("korapy.quotacli.snapshot", return_value=quota_view()),
            mock.patch("korapy.drivestate.drive_status", return_value={}),
            mock.patch("korapy.coordevents.unresolved", return_value=[]),
            mock.patch("korapy.doctorrecord.load_last_checks", return_value=None),
            mock.patch("korapy.resources.read_pressure", return_value=(doc_pressure(), [])),
            mock.patch("korapy.snapshot.default_measured", return_value=None),
            mock.patch("korapy.snapshot.default_board_titles", return_value={}),
            mock.patch("korapy.snapshot.default_repo_maps", return_value={}),
        ):
            kwargs = snapshot.collect_kwargs()
        self.assertIsNone(kwargs["project_shares"])


class AgentTitleTest(unittest.TestCase):
    """Ticket 847: agent rows carry the board title; null when unknown.

    The title comes from the board store, joined through the one
    short-to-tracker resolver, so rows key under the entry ticket's
    short repo but read the store's tracker spelling.
    """

    TITLES = {("owner/repo-a", 1): "Fix the flaky board sync"}
    MAPS = {"proj-a": {"repo-a": "owner/repo-a"}}

    def doc(self, rows, board_titles=TITLES, repo_maps=MAPS):
        return doc_of(registry_view=rows, board_titles=board_titles, repo_maps=repo_maps)

    def test_a_reviewer_row_for_a_known_ticket_has_role_project_and_title(self):
        rows = view(
            (entry("r1", project="proj-a", repo="repo-a", number=1, role="reviewer"), "live")
        )
        (row,) = self.doc(rows)["agents"]
        self.assertEqual(row["role"], "reviewer")
        self.assertEqual(row["project"], "proj-a")
        self.assertEqual(row["title"], "Fix the flaky board sync")

    def test_title_is_null_when_the_ticket_is_unknown(self):
        rows = view((entry("w1", project="proj-a", repo="repo-a", number=2), "live"))
        (row,) = self.doc(rows)["agents"]
        self.assertEqual(row["project"], "proj-a")
        self.assertIsNone(row["title"])

    def test_title_is_null_without_a_ticket(self):
        rows = view((entry("t1", repo=None), "live"))
        (row,) = self.doc(rows)["agents"]
        self.assertIsNone(row["title"])

    def test_title_is_null_when_the_board_is_unreadable(self):
        rows = view((entry("r1", project="proj-a", repo="repo-a", number=1), "live"))
        (row,) = self.doc(rows, board_titles=ValueError("store unreadable"))["agents"]
        self.assertIsNone(row["title"])

    def test_a_short_spelling_without_a_map_never_guesses(self):
        rows = view((entry("r1", project="proj-a", repo="repo-a", number=1), "live"))
        (row,) = self.doc(rows, repo_maps=None)["agents"]
        self.assertIsNone(row["title"])


class CollectDegradeTitlesTest(unittest.TestCase):
    """Ticket 891: `collect_kwargs` degrades unreadable joins to null titles.

    An unreadable board store or unresolvable repo maps must not fail
    the snapshot: the collector degrades both to None, and the built
    rows carry a null title, exactly like the old UI.
    """

    def collect(self, rows):
        with (
            mock.patch("korapy.snapshot._settings_root", return_value=None),
            mock.patch("korapy.settings.load", return_value=resolved_settings()),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.registry.load_all", return_value=[]),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.units.tree_table", return_value={}),
            mock.patch("korapy.registry.visible", return_value=rows),
            mock.patch("korapy.accounts.providers", return_value=[]),
            mock.patch("korapy.quota_ledger.load", return_value={}),
            mock.patch("korapy.quotacli.snapshot", return_value=quota_view()),
            mock.patch("korapy.drivestate.drive_status", return_value={}),
            mock.patch("korapy.coordevents.unresolved", return_value=[]),
            mock.patch("korapy.doctorrecord.load_last_checks", return_value=None),
            mock.patch("korapy.resources.read_pressure", return_value=(doc_pressure(), [])),
            mock.patch("korapy.snapshot.default_measured", return_value=None),
            mock.patch("korapy.board.open_store", side_effect=OSError("store unreadable")),
            mock.patch(
                "korapy.repomaps.production_repo_maps",
                side_effect=ValueError("maps unresolvable"),
            ),
        ):
            return snapshot.collect_kwargs()

    def test_unreadable_store_and_maps_degrade_to_null_titles(self):
        rows = view(
            (entry("r1", project="proj-a", repo="repo-a", number=1, role="reviewer"), "live")
        )
        kwargs = self.collect(rows)
        self.assertIsNone(kwargs["board_titles"])
        self.assertIsNone(kwargs["repo_maps"])
        (row,) = snapshot.build(**kwargs)["agents"]
        self.assertEqual(row["role"], "reviewer")
        self.assertEqual(row["project"], "proj-a")
        self.assertIsNone(row["title"])


class ErrorHelpers(unittest.TestCase):
    def test_error_text_prefers_the_message(self):
        self.assertEqual(snapshot.error_text(ValueError("ledger gone")), "ledger gone")

    def test_error_text_falls_back_to_repr(self):
        self.assertEqual(snapshot.error_text(ValueError()), "ValueError()")

    def test_is_error_section_matches_exactly(self):
        self.assertTrue(snapshot.is_error_section({"error": "gone"}))
        for other in ({"error": "gone", "extra": 1}, {}, [], None, "gone", 0):
            with self.subTest(other=other):
                self.assertFalse(snapshot.is_error_section(other))


class HumanFinishedCount(unittest.TestCase):
    """A hand-crafted non-finite finished count reads as 0, like the dashboard."""

    def first_line(self, finished):
        doc = {
            "agents": [],
            "fleet_header": {
                "host": HOST,
                "now": T0,
                "agents_live": 0,
                "agents_stale": 0,
                "agents_finished": finished,
            },
        }
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            snapshot._show(doc)
        return out.getvalue().splitlines()[0]

    def test_nan_finished_reads_zero(self):
        line = self.first_line(float("nan"))
        self.assertIn("0 finished", line)
        self.assertNotIn("nan", line)

    def test_infinite_finished_reads_zero(self):
        for value in (float("inf"), float("-inf")):
            with self.subTest(value=value):
                line = self.first_line(value)
                self.assertIn("0 finished", line)
                self.assertNotIn("inf", line)

    def test_finite_finished_passes_through(self):
        self.assertIn("2 finished", self.first_line(2))

    def test_non_number_finished_reads_zero(self):
        for value in (True, "2", None):
            with self.subTest(value=value):
                line = self.first_line(value)
                self.assertIn("0 finished", line)


class CapacityAgreesWithRegistry(unittest.TestCase):
    def test_capacity_ignores_other_hosts(self):
        foreign = entry("a9", repo="repo-b", number=9)
        foreign["host"] = "host-2"
        doc = doc_of(registry_view=view((entry("a1"), "live"), (foreign, "live")))
        self.assertEqual(doc["capacity"]["live"], 1)

    def test_capacity_counts_match_counted_tickets(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        alive = lambda pid: True  # noqa: E731 - one-line test fake
        now = T0
        registry.register(
            "a1",
            "omp",
            ticket=registry.make_ticket("repo-a", 1, "proj-a"),
            now=now - 10,
            path=tmp,
            host=HOST,
            alive=alive,
        )
        registry.register(
            "a2",
            "omp",
            ticket=registry.make_ticket("repo-a", 1, "proj-a"),
            now=now - 10,
            path=tmp,
            host=HOST,
            alive=alive,
        )
        registry.register(
            "a3",
            "omp",
            ticket=registry.make_ticket("repo-b", 2, "proj-b"),
            now=now - 1200,
            path=tmp,
            host=HOST,
            alive=alive,
        )
        registry.register("a4", "omp", now=now - 10, path=tmp, host=HOST, alive=alive)
        registry.done("a3", now=now - 5, path=tmp)
        cfg = registry.default_config()
        rows = registry.visible(now, cfg=cfg, path=tmp, alive=alive, host=HOST)
        counted = registry.counted_tickets(now, cfg=cfg, path=tmp, alive=alive, host=HOST)
        doc = snapshot.build(now, HOST, rows, quota_view(), config(), usage)
        self.assertEqual(doc["capacity"]["live"], len(counted))
        self.assertEqual(sum(doc["capacity"]["by_project"].values()), len(counted))


def golden_section():
    rows = view(
        (entry("a1", role="worker"), "live"),
        (entry("a2", role="reviewer", repo="repo-b", number=2), "live"),
        (entry("a9", repo="repo-b", number=9), "live"),
        (entry("s1", project="proj-b", state="stale", age=700), "stale"),
    )
    rows[2][0]["host"] = "host-2"
    measured = {
        ("agent", "a1"): R.Measured(cpu_usage_usec=5000, memory_mb=12.5, pids=8),
        ("project", "proj-a"): R.Measured(cpu_usage_usec=6000, memory_mb=20.0, pids=12),
    }

    def fake(scope, name, project=None):
        return measured.get((scope, name))

    return snapshot.resources_section(
        rows,
        HOST,
        doc_limits(),
        R.Pressure(
            load_per_cpu=0.4,
            mem_available_pct=55.0,
            saturated=False,
            cpu_some_avg10=0.02,
            memory_some_avg10=0.01,
            ncpu=4,
            load_1min=1.6,
            mem_total_mb=7812.5,
            mem_available_mb=4296.9,
        ),
        [],
        fake,
        live_by_owner={"proj-a": ["a1", "a2"]},
        project_names={"proj-a", "proj-b"},
    )


class ResourcesSection(unittest.TestCase):
    def test_section_matches_the_golden_file(self):
        golden = os.path.join(os.path.dirname(__file__), "golden", "snapshot-resources.json")
        with open(golden, encoding="utf-8") as handle:
            self.assertEqual(golden_section(), json.load(handle))

    def test_section_key_order_is_stable(self):
        self.assertEqual(
            list(golden_section()),
            [
                "schema_version",
                "host_budget",
                "charged",
                "by_project",
                "measured_by_project",
                "agents",
                "pressure",
                "notes",
            ],
        )

    def test_rows_time_against_the_given_clock(self):
        from korapy import dashboard

        real = dashboard.agent_state
        moments = []

        def spy(entry, state, now, **kwargs):
            moments.append(now)
            return real(entry, state, now, **kwargs)

        rows = default_rows()
        with mock.patch.object(dashboard, "agent_state", spy):
            snapshot.resources_section(
                rows,
                HOST,
                doc_limits(),
                doc_pressure(),
                [],
                None,
                live_by_owner=live_listing(rows),
                project_names=names_of(rows),
                now=T0,
            )
        self.assertTrue(moments)
        self.assertTrue(all(moment == T0 for moment in moments))

    def test_no_budget_still_reports_charged_and_pressure(self):
        section = snapshot.resources_section(
            view((entry("a1", role="worker"), "live")),
            HOST,
            R.Limits(host=None, roles={"worker": {"cpu_m": 1, "memory_mb": 1, "pids": 1}}),
            None,
            ["note: /proc/loadavg unreadable"],
            None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        self.assertIsNone(section["host_budget"])
        self.assertEqual(section["charged"], {"cpu_m": 1, "memory_mb": 1, "pids": 1})
        self.assertEqual(section["pressure"]["load_per_cpu"], None)
        self.assertEqual(section["notes"], ["note: /proc/loadavg unreadable"])

    def test_unknown_role_charges_zero_like_the_launch_gate(self):
        rows = view(
            (entry("w1", role="worker"), "live"),
            (entry("x1", role="bogus"), "live"),
        )
        section = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            None,
            live_by_owner={"proj-a": ["w1", "x1"]},
            project_names={"proj-a"},
        )
        charged = {row["id"]: row["charged"] for row in section["agents"]}
        self.assertEqual(charged["w1"], {"cpu_m": 1000, "memory_mb": 2048, "pids": 100})
        self.assertEqual(charged["x1"], {"cpu_m": 0, "memory_mb": 0, "pids": 0})

    def test_measured_defaults_to_null_and_survives_a_broken_reader(self):
        def boom(scope, name, project=None):
            raise OSError("slice gone")

        section = snapshot.resources_section(
            view((entry("a1", role="worker"), "live")),
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            boom,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        self.assertIsNone(section["agents"][0]["measured"])
        self.assertIsNone(section["measured_by_project"]["proj-a"])

    def test_agent_without_a_project_pays_its_prefix_owner(self):
        seen = []

        def fake(scope, name, project=None):
            seen.append((scope, name, project))
            return None

        section = snapshot.resources_section(
            view((entry("solo", repo=None), "live")),
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            fake,
            live_by_owner={"proj-b": ["solo"]},
            project_names={"proj-b"},
        )
        self.assertEqual(section["charged"], {"cpu_m": 1000, "memory_mb": 2048, "pids": 100})
        self.assertEqual(section["by_project"], {"proj-b": section["charged"]})
        self.assertNotIn("", section["by_project"])
        agent = section["agents"][0]
        self.assertIsNone(agent["project"])
        self.assertEqual(agent["charged"], section["charged"])
        self.assertIsNone(agent["measured"])
        self.assertEqual(seen, [("agent", "solo", "proj-b"), ("project", "proj-b", None)])
        self.assertIsNone(section["measured_by_project"]["proj-b"])


class ChargedMatchesGate(unittest.TestCase):
    """The snapshot charges exactly what the launch gate charges.

    Both read the same shared sum over the same registry view and the
    same units listing: a crashed agent (registry live, unit gone)
    holds no share in either, and an agent with no ticket project pays
    its prefix owner, never an empty name.
    """

    PREFIX_A = "pa-"
    PREFIX_B = "pb-"
    UNIT_A = "pa-lib-5"
    UNIT_B = "pb-web-3"
    UNIT_GONE = "pa-db-7"
    ROLES = {
        "worker": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
        "reviewer": {"cpu_m": 500, "memory_mb": 1024, "pids": 50},
    }
    WORKER = {"cpu_m": 1000, "memory_mb": 2048, "pids": 100}
    REVIEWER = {"cpu_m": 500, "memory_mb": 1024, "pids": 50}

    def rows(self):
        return [
            (
                {
                    "id": self.UNIT_A,
                    "role": "worker",
                    "ticket": {"project": "proj-a", "repo": "lib", "number": 5},
                    "host": HOST,
                },
                "live",
            ),
            ({"id": self.UNIT_B, "role": "reviewer", "ticket": None, "host": HOST}, "live"),
            (
                {
                    "id": self.UNIT_GONE,
                    "role": "worker",
                    "ticket": {"project": "proj-a", "repo": "db", "number": 7},
                    "host": HOST,
                },
                "live",
            ),
        ]

    def listing(self):
        table = {
            self.PREFIX_A: [(self.UNIT_A, "active", "running")],
            self.PREFIX_B: [(self.UNIT_B, "active", "running")],
        }
        return table.__getitem__

    def registered(self):
        from types import SimpleNamespace

        return [
            SimpleNamespace(name="proj-a", unit_prefix=self.PREFIX_A),
            SimpleNamespace(name="proj-b", unit_prefix=self.PREFIX_B),
        ]

    def gate_charged(self, rows):
        from korapy import launch

        with mock.patch("korapy.registry.visible", return_value=list(rows)):
            charged, _holders = launch._charged_usage(
                "proj-a",
                self.PREFIX_A,
                self.registered(),
                self.listing(),
                dict(self.ROLES),
                None,
                T0,
            )
            return charged

    def test_a_crashed_agent_is_charged_by_neither(self):
        rows = self.rows()
        charged = self.gate_charged(rows)
        self.assertEqual(charged.total, R.Usage(1500, 3072, 150), "the gone unit holds no share")
        section = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            None,
            live_by_owner={"proj-a": [self.UNIT_A], "proj-b": [self.UNIT_B]},
            project_names={"proj-a", "proj-b"},
        )
        self.assertEqual(section["charged"], {"cpu_m": 1500, "memory_mb": 3072, "pids": 150})

    def test_snapshot_totals_equal_the_gate_for_the_same_inputs(self):
        rows = self.rows()
        charged = self.gate_charged(rows)
        section = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            None,
            live_by_owner={"proj-a": [self.UNIT_A], "proj-b": [self.UNIT_B]},
            project_names={"proj-a", "proj-b"},
        )
        self.assertEqual(section["charged"], R.usage_dict(charged.total))
        self.assertEqual(
            section["by_project"],
            {name: R.usage_dict(used) for name, used in charged.by_project.items()},
        )
        self.assertEqual(
            section["by_project"],
            {"proj-a": dict(self.WORKER), "proj-b": dict(self.REVIEWER)},
        )
        self.assertNotIn("", section["by_project"])

    def test_snapshot_keyed_by_project_name_matches_the_gate(self):
        """The snapshot way (project name as key) equals the gate's sum.

        Registered projects proj-a/pa- and proj-b/pb-, one ticketed unit
        and one ticketless unit under the local prefix: the snapshot must
        report the gate's totals and by_project keys, with no phantom
        prefix key and no double charge.
        """
        from korapy import launch

        rows = [
            (
                {
                    "id": "pa-lib-5",
                    "role": "worker",
                    "ticket": {"project": "proj-a", "repo": "lib", "number": 5},
                    "host": HOST,
                },
                "live",
            ),
            ({"id": "pa-ops-9", "role": "reviewer", "ticket": None, "host": HOST}, "live"),
            ({"id": "pb-web-3", "role": "reviewer", "ticket": None, "host": HOST}, "live"),
        ]
        table = {
            self.PREFIX_A: [
                ("pa-lib-5", "active", "running"),
                ("pa-ops-9", "active", "running"),
            ],
            self.PREFIX_B: [("pb-web-3", "active", "running")],
        }

        def list_fn(prefix):
            return list(table.get(prefix, []))

        with mock.patch("korapy.registry.visible", return_value=list(rows)):
            charged, _holders = launch._charged_usage(
                "proj-a",
                self.PREFIX_A,
                self.registered(),
                list_fn,
                dict(self.ROLES),
                None,
                T0,
            )
        listing = R.live_units_by_owner(
            [(item.name, item.unit_prefix) for item in self.registered()],
            "proj-a",
            self.PREFIX_A,
            list_fn,
        )
        self.assertEqual(set(listing), {"proj-a", "proj-b"})
        section = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            None,
            live_by_owner=listing,
            project_names={"proj-a", "proj-b"},
        )
        self.assertEqual(section["charged"], R.usage_dict(charged.total))
        self.assertEqual(
            section["by_project"],
            {name: R.usage_dict(used) for name, used in charged.by_project.items()},
        )
        self.assertEqual(
            section["by_project"],
            {
                "proj-a": {"cpu_m": 1500, "memory_mb": 3072, "pids": 150},
                "proj-b": dict(self.REVIEWER),
            },
        )
        self.assertNotIn("pa-", section["by_project"])

    def test_a_hand_corrupted_entry_charges_and_reads_unticketed(self):
        """Ticket 2214: a partial ticket never turns the gate into a config error.

        The registry loader accepts any JSON object, so a hand-edited
        entry with a partial ticket (or a non-string role) still loads.
        The gate charges it as before and reads its holder with no
        ticket through the same role normalization the charge path
        uses, instead of refusing every launch for the project with
        exit 4: a non-string role zero-charges, so its holder never
        claims the default role's cost.
        """
        from korapy import launch

        rows = [
            ({"id": self.UNIT_A, "role": 5, "ticket": {"repo": "lib"}, "host": HOST}, "live"),
        ]

        with mock.patch("korapy.registry.visible", return_value=list(rows)):
            charged, holders = launch._charged_usage(
                "proj-a",
                self.PREFIX_A,
                self.registered(),
                self.listing(),
                dict(self.ROLES),
                None,
                T0,
            )
        self.assertEqual(charged.by_project["proj-a"], R.Usage(0, 0, 0))
        (holder,) = holders["proj-a"]
        self.assertEqual((holder.repo, holder.number), ("", 0))
        with self.assertRaises(R.LimitsError):
            R.role_charge(dict(self.ROLES), holder.role)

    def test_no_projects_ticketless_unit_keys_match(self):
        """Gate and snapshot key an unregistered ticketless unit the same way."""
        from korapy import launch

        unit = "korapy-agent-lib-5"
        rows = [({"id": unit, "role": None, "ticket": None, "host": HOST}, "live")]

        def list_fn(prefix):
            self.assertEqual(prefix, "korapy-agent-")
            return [(unit, "active", "running")]

        with mock.patch("korapy.registry.visible", return_value=list(rows)):
            charged, _holders = launch._charged_usage(
                "korapy-agent-",
                "korapy-agent-",
                [],
                list_fn,
                dict(self.ROLES),
                None,
                T0,
            )
        section = snapshot.resources_section(
            rows,
            HOST,
            doc_limits(),
            doc_pressure(),
            [],
            None,
            live_by_owner={"korapy-agent-": [unit]},
            project_names=[],
        )
        self.assertEqual(set(charged.by_project), set(section["by_project"]))
        self.assertEqual(set(section["by_project"]), {"korapy-agent-"})
        self.assertNotIn("", section["by_project"])


class MappingLimitsBranch(unittest.TestCase):
    def test_mapping_limits_charge_like_objects(self):
        section = snapshot.resources_section(
            view((entry("a1", role="worker"), "live")),
            HOST,
            {
                "host": {"cpu_m": 8000, "memory_mb": 16000, "pids": 4096},
                "roles": {
                    "worker": {"cpu_m": 1000, "memory_mb": 2048, "pids": 100},
                    "reviewer": {"cpu_m": 500, "memory_mb": 1024, "pids": 50},
                },
            },
            doc_pressure(),
            [],
            None,
            live_by_owner={"proj-a": ["a1"]},
            project_names={"proj-a"},
        )
        self.assertEqual(section["charged"], {"cpu_m": 1000, "memory_mb": 2048, "pids": 100})
        self.assertEqual(section["host_budget"], {"cpu_m": 8000, "memory_mb": 16000, "pids": 4096})

    def test_falsy_non_mapping_roles_raise(self):
        rows = view((entry("a1", role="worker"), "live"))
        host = {"cpu_m": 8000, "memory_mb": 16000, "pids": 4096}
        for bad in (0, "", [], False):
            with self.subTest(roles=bad):
                with self.assertRaises(R.LimitsError):
                    snapshot.resources_section(
                        rows,
                        HOST,
                        {"host": dict(host), "roles": bad},
                        doc_pressure(),
                        [],
                        None,
                        live_by_owner={"proj-a": ["a1"]},
                        project_names={"proj-a"},
                    )
        self.assertEqual(R.LimitsError.exit_code, 4)

    def test_missing_or_null_roles_charge_the_default(self):
        rows = view((entry("a1", role="worker"), "live"))
        host = {"cpu_m": 8000, "memory_mb": 16000, "pids": 4096}
        for limits in ({"host": dict(host)}, {"host": dict(host), "roles": None}):
            with self.subTest(limits=limits):
                section = snapshot.resources_section(
                    rows,
                    HOST,
                    limits,
                    doc_pressure(),
                    [],
                    None,
                    live_by_owner={"proj-a": ["a1"]},
                    project_names={"proj-a"},
                )
                self.assertEqual(
                    section["charged"], {"cpu_m": 1000, "memory_mb": 2048, "pids": 100}
                )

    def test_non_limits_and_a_non_mapping_listing_raise(self):
        rows = view((entry("a1", role="worker"), "live"))
        for bad in (42, "limits", ["host"]):
            with self.subTest(limits=bad):
                with self.assertRaises(R.LimitsError):
                    snapshot.resources_section(
                        rows,
                        HOST,
                        bad,
                        doc_pressure(),
                        [],
                        None,
                        live_by_owner={"proj-a": ["a1"]},
                        project_names={"proj-a"},
                    )
        for bad in (["a1"], "proj-a", 5, None):
            with self.subTest(live_by_owner=bad):
                with self.assertRaises(R.LimitsError):
                    snapshot.resources_section(
                        rows,
                        HOST,
                        doc_limits(),
                        doc_pressure(),
                        [],
                        None,
                        live_by_owner=bad,
                        project_names={"proj-a"},
                    )
        self.assertEqual(R.LimitsError.exit_code, 4)


class DefaultMeasured(unittest.TestCase):
    def test_agent_scope_reads_the_leaf(self):
        from korapy import units

        measured = R.Measured(cpu_usage_usec=5000, memory_mb=12.5, pids=8)
        with mock.patch("korapy.resources.read_slice_use", return_value=(measured, [])) as reader:
            got = snapshot.default_measured("agent", "korapy-agent-lib-5", "proj-a")
        self.assertEqual(got, measured)
        (directory,), _ = reader.call_args
        self.assertEqual(directory, units.agent_cgroup("proj-a", "korapy-agent-lib-5"))

    def test_project_scope_reads_the_slice(self):
        from korapy import units

        measured = R.Measured(cpu_usage_usec=6000, memory_mb=20.0, pids=12)
        with mock.patch("korapy.resources.read_slice_use", return_value=(measured, [])) as reader:
            got = snapshot.default_measured("project", "proj-a")
        self.assertEqual(got, measured)
        (directory,), _ = reader.call_args
        self.assertEqual(directory, units.project_cgroup("proj-a"))

    def test_scopes_without_a_subject_read_null_without_reading(self):
        with mock.patch(
            "korapy.resources.read_slice_use",
            side_effect=AssertionError("must not read"),
        ):
            self.assertIsNone(snapshot.default_measured("agent", "korapy-agent-lib-5", None))
            self.assertIsNone(snapshot.default_measured("agent", "korapy-agent-lib-5", ""))
            self.assertIsNone(snapshot.default_measured("project", None))
            self.assertIsNone(snapshot.default_measured("project", ""))
            self.assertIsNone(snapshot.default_measured("bogus", "x", "proj-a"))

    def test_an_unreadable_leaf_and_a_bad_unit_read_null(self):
        with mock.patch("korapy.resources.read_slice_use", side_effect=OSError("slice gone")):
            self.assertIsNone(snapshot.default_measured("agent", "korapy-agent-lib-5", "proj-a"))
        with mock.patch(
            "korapy.resources.read_slice_use",
            side_effect=AssertionError("must not read"),
        ):
            self.assertIsNone(snapshot.default_measured("agent", "not a unit!", "proj-a"))


class HubPathNeverWritesTheLedger(unittest.TestCase):
    def test_report_and_snapshot_build_with_writes_rigged_to_fail(self):
        from korapy import host_ledger

        with (
            mock.patch.object(host_ledger, "update", side_effect=AssertionError("must not write")),
            mock.patch.object(host_ledger, "ensure", side_effect=AssertionError("must not write")),
        ):
            report = R.capacity_report(
                host_budget={"cpu_m": 1, "memory_mb": 1, "pids": 1},
                charged=R.Charged(total=R.Usage()),
                pressure=R.Pressure(),
            )
            section = golden_section()
            doc = doc_of()
        self.assertEqual(report["schema_version"], 1)
        self.assertIn("charged", section)
        self.assertIn("resources", doc)

    def test_report_and_snapshot_modules_never_name_the_ledger(self):
        import ast

        for dotted in ("korapy.snapshot", "korapy.resources"):
            path = os.path.join("src", *dotted.split(".")) + ".py"
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read())
            names = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    names.add(node.id)
                elif isinstance(node, ast.Attribute):
                    names.add(node.attr)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for alias in node.names:
                        names.add(alias.name.split(".")[0])
                        if alias.asname:
                            names.add(alias.asname)
            self.assertNotIn("host_ledger", names, dotted)
            self.assertNotIn("ledger_path", names, dotted)


class CliExits(unittest.TestCase):
    def run_main(self, argv, registry_view=None, quota=None, resolved=None, usage_fn=None):
        if registry_view is None:
            registry_view = view((entry("a1"), "live"))
        if quota is None:
            quota = quota_view()
        if resolved is None:
            resolved = resolved_settings()
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("korapy.registry.visible", return_value=registry_view),
            mock.patch("korapy.accounts.providers", return_value=[]),
            mock.patch("korapy.quota_ledger.load", return_value={"readings": {}, "marks": {}}),
            mock.patch("korapy.settings.load", return_value=resolved),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.drivestate.drive_status", return_value={"last_exit": 0}),
            mock.patch(
                "korapy.resources.read_pressure",
                return_value=(R.Pressure(load_per_cpu=0.4), []),
            ),
            mock.patch("korapy.snapshot.default_measured", return_value=None),
            mock.patch("socket.gethostname", return_value=HOST),
            mock.patch("shutil.disk_usage", side_effect=lambda path: (1000, 400, 600)),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            if isinstance(quota, Exception):
                with mock.patch("korapy.quotacli.snapshot", side_effect=quota):
                    code = cli.main(argv)
            else:
                code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_json_output_parses_with_exact_key_order(self):
        code, out, _ = self.run_main(["snapshot", "--json"])
        self.assertEqual(code, 0)
        doc = json.loads(out)
        self.assertEqual(
            list(doc),
            [
                "schema_version",
                "fleet_header",
                "agents",
                "agents_summary",
                "quota",
                "capacity",
                "resources",
                "disk",
                "drive",
                "tickets",
                "pipeline",
                "projects",
                "needs_you",
                "attention",
                "plan",
                "github",
                "holds",
                "limits",
            ],
        )
        self.assertEqual(doc["schema_version"], 18)
        self.assertEqual(len(doc["agents"]), 1)
        self.assertEqual(doc["drive"], {"last_exit": 0})
        self.assertEqual(doc["resources"]["schema_version"], 1)

    def test_ok_human_output(self):
        code, out, _ = self.run_main(["snapshot"])
        self.assertEqual(code, 0)
        self.assertIn("a1", out)

    def test_human_output_reports_charged_and_pressure(self):
        code, out, _ = self.run_main(["snapshot"])
        self.assertEqual(code, 0)
        self.assertIn("resources: charged", out)
        self.assertIn("pressure:", out)

    def test_human_output_shows_reviewer_vs_worker(self):
        rows = view(
            (entry("w1", role="worker"), "live"),
            (entry("r1", role="reviewer"), "live"),
        )
        code, out, _ = self.run_main(["snapshot"], registry_view=rows)
        self.assertEqual(code, 0)
        self.assertIn("  worker  ", out)
        self.assertIn("  reviewer  ", out)

    def test_section_error_still_exits_zero(self):
        code, out, _ = self.run_main(["snapshot", "--json"], quota=ValueError("pool gone"))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["quota"], {"error": "pool gone"})

    def test_settings_error_exits_four(self):
        from korapy import settings

        with (
            mock.patch("korapy.settings.load", side_effect=settings.SettingsError("bad cap")),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["snapshot", "--json"]), 4)

    def test_nothing_readable_exits_three(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("korapy.registry.visible", side_effect=OSError("gone")),
            mock.patch("korapy.accounts.providers", side_effect=OSError("gone")),
            mock.patch("korapy.settings.load", return_value=resolved_settings()),
            mock.patch(
                "korapy.projects.load_all",
                side_effect=projects.ProjectsError("gone"),
            ),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.paths.state_dir", side_effect=OSError("gone")),
            mock.patch(
                "korapy.resources.read_pressure",
                return_value=(R.Pressure(), ["note: gone"]),
            ),
            mock.patch("socket.gethostname", return_value=HOST),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(cli.main(["snapshot", "--json"]), 3)
        self.assertEqual(out.getvalue(), "")

    def test_only_drive_healthy_exits_zero(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("korapy.registry.visible", side_effect=OSError("gone")),
            mock.patch("korapy.accounts.providers", side_effect=OSError("gone")),
            mock.patch("korapy.settings.load", return_value=resolved_settings()),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.drivestate.drive_status", return_value={"last_exit": 0}),
            mock.patch("korapy.paths.cache_dir", side_effect=OSError("gone")),
            mock.patch(
                "korapy.resources.read_pressure",
                return_value=(R.Pressure(), ["note: gone"]),
            ),
            mock.patch("socket.gethostname", return_value=HOST),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            self.assertEqual(cli.main(["snapshot", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["drive"], {"last_exit": 0})


class BusyCommandRows(unittest.TestCase):
    """Ticket 1089: a live, busy unit reads its command, never stalled."""

    UNIT = "korapy-agent-lib-5"

    def rows(self):
        return view(
            (entry(self.UNIT, age=900, note=""), "live"),
            (entry("idle-1", age=900, note=""), "stale"),
        )

    def trees(self, alive=True, procs=()):
        return {self.UNIT: {"alive": alive, "procs": list(procs)}}

    def by_id(self, doc):
        return {row["id"]: row for row in doc["agents"]}

    def test_busy_row_names_the_command_and_its_age(self):
        procs = [{"pid": 101, "age_s": 840.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = self.by_id(doc_of(registry_view=self.rows(), unit_trees=self.trees(procs=procs)))
        busy, idle = rows[self.UNIT], rows["idle-1"]
        self.assertEqual(busy["state"], "live")
        self.assertEqual(busy["derived"], "working")
        self.assertEqual(busy["doing"], "running make check, 14 min")
        self.assertEqual(busy["doing_source"], "command")
        self.assertEqual(busy["command"], "make check")
        self.assertEqual(busy["command_age_s"], 840.0)
        self.assertEqual(idle["derived"], "stalled")
        self.assertIsNone(idle["command"])
        self.assertIsNone(idle["command_age_s"])

    def test_non_live_rows_carry_no_command(self):
        procs = [{"pid": 101, "age_s": 840.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = view(
            (entry(self.UNIT, state="stale", age=900, note=""), "stale"),
            (entry("done-1", state="finished", age=900, note=""), "finished"),
        )
        got = self.by_id(doc_of(registry_view=rows, unit_trees=self.trees(procs=procs)))
        for row in got.values():
            self.assertIsNone(row["command"])
            self.assertIsNone(row["command_age_s"])
        self.assertEqual(got[self.UNIT]["derived"], "stalled")

    def test_dead_unit_reads_no_command(self):
        rows = self.by_id(doc_of(registry_view=self.rows(), unit_trees=self.trees(alive=False)))
        self.assertIsNone(rows[self.UNIT]["command"])
        self.assertIsNone(rows[self.UNIT]["command_age_s"])

    def test_unknown_procs_row_carries_no_command(self):
        trees = {self.UNIT: {"alive": True, "procs": None}}
        rows = self.by_id(doc_of(registry_view=self.rows(), unit_trees=trees))
        self.assertIsNone(rows[self.UNIT]["command"])
        self.assertIsNone(rows[self.UNIT]["command_age_s"])

    def test_old_hot_child_without_advance_carries_no_command(self):
        procs = [{"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = self.by_id(doc_of(registry_view=self.rows(), unit_trees=self.trees(procs=procs)))
        self.assertIsNone(rows[self.UNIT]["command"])
        self.assertIsNone(rows[self.UNIT]["command_age_s"])
        self.assertEqual(rows[self.UNIT]["doing"], "unknown")

    def test_old_child_with_advancing_cpu_names_the_command(self):
        procs = [{"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = view(
            (
                dict(entry(self.UNIT, age=900, note=""), unit_cpu_s=100.0, unit_cpu_at=T0 - 300),
                "live",
            ),
            (entry("idle-1", age=900, note=""), "stale"),
        )
        got = self.by_id(doc_of(registry_view=rows, unit_trees=self.trees(procs=procs)))
        self.assertEqual(got[self.UNIT]["command"], "make check")
        self.assertEqual(got[self.UNIT]["command_age_s"], 2000.0)

    def test_advancing_cpu_from_a_sample_older_than_stale_names_no_command(self):
        procs = [{"pid": 101, "age_s": 2000.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = view(
            (
                dict(entry(self.UNIT, age=900, note=""), unit_cpu_s=100.0, unit_cpu_at=T0 - 3600),
                "live",
            ),
            (entry("idle-1", age=900, note=""), "stale"),
        )
        got = self.by_id(doc_of(registry_view=rows, unit_trees=self.trees(procs=procs)))
        self.assertIsNone(got[self.UNIT]["command"])
        self.assertIsNone(got[self.UNIT]["command_age_s"])

    def test_without_trees_rows_read_as_before(self):
        rows = self.by_id(doc_of(registry_view=self.rows()))
        self.assertIsNone(rows[self.UNIT]["command"])
        self.assertEqual(rows[self.UNIT]["doing"], "unknown")

    def test_other_host_trees_are_ignored(self):
        procs = [{"pid": 101, "age_s": 840.0, "cpu_s": 300.0, "argv": ["make", "check"]}]
        rows = view((entry(self.UNIT, age=900, note=""), "live"))
        rows[0][0]["host"] = "host-2"
        doc = doc_of(registry_view=rows, unit_trees=self.trees(procs=procs))
        (row,) = doc["agents"]
        self.assertIsNone(row["command"])

    def test_mid_collect_registration_reads_heartbeat_only(self):
        rows = view((entry(self.UNIT, age=900, note=""), "stale"))
        got = self.by_id(doc_of(registry_view=rows, unit_trees={}))
        self.assertEqual(got[self.UNIT]["derived"], "stalled")
        self.assertIsNone(got[self.UNIT]["command"])
        self.assertIsNone(got[self.UNIT]["command_age_s"])


class DefaultUnitTrees(unittest.TestCase):
    """Ticket 1089: the collector resolves unit ids and reads one table."""

    UNIT = "korapy-agent-lib-5"

    def test_unit_ids_under_known_prefixes_are_read(self):
        entries = [{"id": self.UNIT, "host": HOST}]
        with mock.patch("korapy.units.tree_table", return_value="TABLE") as table:
            self.assertEqual(registry.default_unit_trees(entries, ["korapy-agent-"], HOST), "TABLE")
        table.assert_called_once_with([self.UNIT])

    def test_foreign_and_other_host_ids_are_never_read(self):
        entries = [
            {"id": "codex-abc", "host": HOST},
            {"id": self.UNIT, "host": "host-2"},
        ]
        with mock.patch("korapy.units.tree_table", return_value={}) as table:
            self.assertEqual(registry.default_unit_trees(entries, ["korapy-agent-"], HOST), {})
        table.assert_called_once_with([])

    def test_hostless_ids_are_never_read(self):
        entries = [{"id": self.UNIT}]
        with mock.patch("korapy.units.tree_table", return_value={}) as table:
            self.assertEqual(registry.default_unit_trees(entries, ["korapy-agent-"], HOST), {})
        table.assert_called_once_with([])

    def test_an_unreadable_table_reads_as_no_table(self):
        entries = [{"id": self.UNIT, "host": HOST}]
        with mock.patch("korapy.units.tree_table", side_effect=OSError("no bus")):
            self.assertIsNone(registry.default_unit_trees(entries, ["korapy-agent-"], HOST))

    def test_collect_kwargs_forwards_the_table_to_visible(self):
        seen = {}
        view_rows = view((entry("a1", age=900, note=""), "stale"))

        def fake_visible(now, cfg=None, **kw):
            seen.update(kw)
            return view_rows

        gathered = {}

        def fake_gather(**kw):
            gathered.update(kw)
            return {"issues": []}

        with (
            mock.patch("korapy.tickets.gather", side_effect=fake_gather),
            mock.patch("korapy.snapshot._settings_root", return_value=None),
            mock.patch("korapy.settings.load", return_value=resolved_settings()),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.registry.load_all", return_value=[]),
            mock.patch("korapy.units.tree_table", return_value="TABLE"),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.registry.visible", side_effect=fake_visible),
            mock.patch("korapy.accounts.providers", return_value=[]),
            mock.patch("korapy.quota_ledger.load", return_value={}),
            mock.patch("korapy.quotacli.snapshot", return_value=quota_view()),
            mock.patch("korapy.drivestate.drive_status", return_value={}),
            mock.patch("korapy.coordevents.unresolved", return_value=[]),
            mock.patch("korapy.doctorrecord.load_last_checks", return_value=None),
            mock.patch("korapy.resources.read_pressure", return_value=(doc_pressure(), [])),
            mock.patch("korapy.snapshot.default_measured", return_value=None),
            mock.patch("korapy.snapshot.default_board_titles", return_value={}),
            mock.patch("korapy.snapshot.default_repo_maps", return_value={}),
        ):
            kwargs = snapshot.collect_kwargs()
        self.assertEqual(kwargs["unit_trees"], "TABLE")
        self.assertEqual(seen.get("trees"), "TABLE")
        # The ticket section judges workers by these same rows.
        self.assertIs(gathered.get("registry_view"), view_rows)


class CollectKwargsOpsRoot(unittest.TestCase):
    """Ticket 1975: only a korapy.toml-backed root rides the header.

    `_settings_root` falls back to a registered project covering the
    server cwd even when no korapy.toml exists upward, but `answer
    --root` rejects such a dir; stamping it would fail every scoped
    send, so the header carries only the `find_root` result and the
    key stays absent otherwise.
    """

    def collect(self, settings_root, found_root):
        # `tickets.gather` loads its own settings further down, so the
        # collector's own root is the first call, not the last write.
        calls = []

        def fake_load(*args, **kwargs):
            calls.append((args, kwargs))
            return resolved_settings()

        with (
            mock.patch("korapy.snapshot._settings_root", return_value=settings_root),
            mock.patch("korapy.settings.find_root", return_value=found_root),
            mock.patch("korapy.settings.load", side_effect=fake_load),
            mock.patch("korapy.projects.load_all", return_value=[]),
            mock.patch("korapy.registry.load_all", return_value=[]),
            mock.patch("korapy.units.tree_table", return_value="TABLE"),
            mock.patch("korapy.units.list_units", return_value=[]),
            mock.patch("korapy.registry.visible", return_value=default_rows()),
            mock.patch("korapy.accounts.providers", return_value=[]),
            mock.patch("korapy.quota_ledger.load", return_value={}),
            mock.patch("korapy.quotacli.snapshot", return_value=quota_view()),
            mock.patch("korapy.drivestate.drive_status", return_value={}),
            mock.patch("korapy.coordevents.unresolved", return_value=[]),
            mock.patch("korapy.doctorrecord.load_last_checks", return_value=None),
            mock.patch("korapy.resources.read_pressure", return_value=(doc_pressure(), [])),
            mock.patch("korapy.snapshot.default_measured", return_value=None),
            mock.patch("korapy.snapshot.default_board_titles", return_value={}),
            mock.patch("korapy.snapshot.default_repo_maps", return_value={}),
        ):
            kwargs = snapshot.collect_kwargs()
        return kwargs, calls

    def test_registered_fallback_without_a_project_file_stamps_nothing(self):
        kwargs, calls = self.collect("/registered/ops", None)
        self.assertIsNone(kwargs["ops_root"])
        self.assertEqual(calls[0], ((), {"root": "/registered/ops"}))
        doc = doc_of(ops_root=kwargs["ops_root"])
        self.assertNotIn("ops_root", doc["fleet_header"])

    def test_a_project_file_upward_stamps_the_found_root(self):
        kwargs, calls = self.collect("/srv/ops", "/srv/ops")
        self.assertEqual(kwargs["ops_root"], "/srv/ops")
        self.assertEqual(calls[0], ((), {"root": "/srv/ops"}))


class DoingSources(unittest.TestCase):
    """Ticket 2217: the doing line leads with the ticket's standing."""

    UNIT = "korapy-agent-lib-5"

    def trees(self, procs):
        return {self.UNIT: {"alive": True, "procs": procs}}

    def ticket(self, **extra):
        row = {
            "repo": "repo-a",
            "number": 1,
            "title": "Do the thing",
            "project": "proj-a",
            "stage": "working",
            "round": 0,
            "blocked_by": [],
            "pull": None,
            "since": None,
            "wait": None,
            "board_status": None,
            "board_matches": True,
        }
        row.update(extra)
        return row

    def busy(self, argv, age=840.0):
        return [{"pid": 101, "age_s": age, "cpu_s": 300.0, "argv": argv}]

    def test_busy_row_with_fresh_note_reads_the_note(self):
        rows = view((entry(self.UNIT, age=10, note="wiring pages"), "live"))
        doc = doc_of(
            registry_view=rows,
            unit_trees=self.trees(self.busy(["make", "check"])),
            tickets_view=[self.ticket()],
        )
        (row,) = doc["agents"]
        self.assertEqual(row["doing"], "wiring pages")
        self.assertEqual(row["doing_source"], "note")

    def test_busy_row_with_stale_note_reads_note_age_beside_sentence(self):
        rows = view((entry(self.UNIT, age=7200, note="fixing things"), "live"))
        doc = doc_of(
            registry_view=rows,
            unit_trees=self.trees(self.busy(["make", "check"])),
            tickets_view=[self.ticket(stage="fixing", round=2, pull=1012)],
        )
        (row,) = doc["agents"]
        self.assertEqual(
            row["doing"],
            "note 2 h old: fixing things; PR 1012 open, fixing, round 2",
        )
        self.assertEqual(row["doing_source"], "note")

    def test_busy_checks_watch_reads_ci_running_beside_the_pull(self):
        rows = view((entry(self.UNIT, age=900, note=""), "live"))
        doc = doc_of(
            registry_view=rows,
            unit_trees=self.trees(
                self.busy(["sh", "-c", "gh", "pr", "checks", "1021", "--watch"], age=300.0)
            ),
            tickets_view=[self.ticket(stage="in review", round=0, pull=1021)],
        )
        (row,) = doc["agents"]
        self.assertEqual(row["doing"], "PR 1021 open, CI running, round 0")
        self.assertEqual(row["doing_source"], "ticket")
        self.assertNotIn("--watch", row["doing"])

    def test_live_reviewer_reads_reviewer_running(self):
        rows = view(
            (entry(self.UNIT, age=900, note=""), "live"),
            (entry("reviewer-1", role="reviewer", age=10, note="reviewing"), "live"),
        )
        doc = doc_of(
            registry_view=rows,
            tickets_view=[self.ticket(stage="in review", round=1, pull=7)],
        )
        by_id = {row["id"]: row for row in doc["agents"]}
        self.assertEqual(by_id[self.UNIT]["doing"], "PR 7 open, reviewer running, round 1")
        self.assertEqual(by_id[self.UNIT]["doing_source"], "ticket")

    def test_broken_registry_view_marks_no_reviewer(self):
        self.assertEqual(snapshot._reviewer_keys(ValueError("gone"), None), set())
        self.assertEqual(snapshot._reviewer_keys(None, None), set())

    def test_recorded_check_failure_reads_ci_red(self):
        rows = view((entry(self.UNIT, age=900, note=""), "live"))
        doc = doc_of(
            registry_view=rows,
            unit_trees=self.trees(self.busy(["make", "check"])),
            tickets_view=[self.ticket(stage="fixing", round=2, pull=1012)],
            needsyou_view={"failed_checks": {("repo-a", 1): T0}},
        )
        (row,) = doc["agents"]
        self.assertEqual(row["doing"], "CI red on PR 1012, fixing, round 2")
        self.assertEqual(row["doing_source"], "ticket")


if __name__ == "__main__":
    unittest.main()
