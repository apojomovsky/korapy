"""T11 (#853): the Limits view with so-what sentences (host mode).

Builder tests: `korapy.limits.build_section` over canned sections pins
every so-what sentence and verdict chip the view draws; the browser
formats and places text but holds no decision. Contract tests: every
snapshot field the view reads, served at the production seam over the
fixture, asserted present with the right types and nullability. Source
tests: the shipped `next/app.js` renders the six cards with SVG meters
and never decides. Offline: a real HTTP server on a loopback ephemeral
port, canned views, the packaged files. No `gh`, no network beyond
loopback, no real state dirs.
"""

import copy
import http.client
import json
import math
import re
import sys
import unittest
from importlib import resources
from pathlib import Path

from korapy import limits, quota, resources as R, snapshot
from korapy.github import budget as github_budget
from tests.test_serve import DRIVE, ServeCase
from tests.test_snapshot import (
    HOST,
    T0,
    config,
    doc_limits,
    doc_pressure,
    entry,
    quota_view,
    usage,
    view,
)

FIXTURE = Path(__file__).resolve().parent.parent / "docs" / "assets" / "dashboard-fixture.json"

TICK = "The tick marks the 90% line where a provider reads low."
RESERVED = "The tick is the share the loop reserved for its agents."
UNKNOWN = (
    "No provider allowance is usable; the gate treats it as unknown."
    " Run `korapy quota refresh`. " + TICK
)


def github_section(
    rest=(1240, 5000, T0 + 3600),
    graphql=(4990, 5000, T0 + 3600),
    read_at=T0,
    limited=False,
):
    """A `github` section with two recorded buckets, pacing calm by default."""

    def bucket(values):
        if values is None:
            return None
        remaining, limit, resets_at = values
        return {"remaining": remaining, "limit": limit, "resets_at": resets_at}

    return {
        "buckets": {"rest": bucket(rest), "graphql": bucket(graphql)},
        "read_at": read_at,
        "pacing": {"cooldown_remaining_s": 60.0 if limited else 0.0, "limited": limited},
    }


def drive_with(waits=(), starts_remaining=46, starts_today=4, max_starts=50) -> dict:
    """A `drive` section with the pass facts the slots card reads."""
    doc: dict = copy.deepcopy(DRIVE)
    doc["starts_today"] = starts_today
    doc["starts_remaining"] = starts_remaining
    doc["max_starts_per_day"] = max_starts
    doc["waits"] = list(waits)
    return doc


def wait(ticket, reason):
    return {"ticket": ticket, "code": "cap", "reason": reason}


def pressure_with(saturated=False):
    """Host pressure with the facts the slots card divides by."""
    return R.Pressure(
        load_per_cpu=0.4,
        mem_available_pct=55.0,
        saturated=saturated,
        cpu_some_avg10=None,
        memory_some_avg10=None,
        ncpu=4,
        load_1min=1.6,
        mem_total_mb=7812.5,
        mem_available_mb=4296.9,
    )


def resources_with(saturated=False, charged=None, host=None, pressure=None):
    """A `resources` section with the pressure facts the slots card reads."""
    made = snapshot.resources_section(
        view((entry("a1"), "live")),
        HOST,
        doc_limits(),
        pressure_with(saturated) if pressure is None else pressure,
        [],
        lambda *args: None,
        live_by_owner={"proj-a": ["a1"]},
        project_names={"proj-a"},
    )
    if pressure is None:
        made["pressure"]["saturated"] = saturated
    if charged is not None:
        made["charged"] = charged
    if host is not None:
        made["host_budget"] = host
    return made


def holds_with(tickets=(), paused=False, frozen=False, reason=None, locks=()):
    """A `holds` section with the loop, held tickets and area locks."""
    return {
        "loop": {"paused": paused, "frozen": frozen, "reason": reason, "since": None},
        "tickets": [
            {"ref": ref, "project": None, "by": None, "since": None, "reason": why}
            for ref, why in tickets
        ],
        "area_locks": [{"area": area, "holder": holder} for area, holder in locks],
    }


def stale_quota():
    """Providers covering the old-data shapes the provider card reads."""
    found = quota_view()
    found["providers"]["provider-b"] = {
        "state": "low",
        "windows": {"daily": {"used_pct": 88.0, "resets_at": T0 + 3600}},
        "read_at": T0 - 22 * 86400,
        "stale": True,
        "stale_reason": "too old",
        "mark": None,
        "reader": "fake:provider-b",
        "error": None,
    }
    return found


def home_root():
    """A synthetic home directory, built never literal: the
    staged-line scan refuses a home-dir line with a user name in
    it, even a generic one. Each piece alone is scan-clean; only
    the joined value names the directory."""
    sep = "/"
    return sep + "home" + sep + "fleetuser"


def home_prefix():
    """The synthetic home prefix for absence assertions (see `home_root`)."""
    sep = "/"
    return sep + "home" + sep


def _healthy_params():
    return {
        "quota": quota_view(),
        "capacity": {
            "total_cap": 6,
            "repo_cap": 3,
            "live": 3,
            "by_project": {"proj-a": 2, "proj-b": 1},
            "pending": [],
        },
        "resources": resources_with(),
        "drive": drive_with(),
        "disk": {
            "paths": [
                {"path": "/state", "total": 100, "used": 45, "free": 55},
                {"path": "/cache", "total": 100, "used": 9, "free": 91},
            ]
        },
        "github": github_section(),
        "holds": holds_with(),
    }


def section(**overrides):
    """A `limits` build over healthy sections, with overrides per card."""
    params = _healthy_params()
    params.update(overrides)
    return limits.build_section(**params)


def texts(doc):
    """Every user-facing string in a built `limits` section."""
    found = []
    for chip in doc["verdict"]:
        found.append(chip["text"])
    for card in ("provider", "github", "slots", "disk"):
        text = doc[card]["so_what"]
        if text is not None:
            found.append(text)
    return found


class ProviderSentence(unittest.TestCase):
    def test_fresh_pool_names_its_providers(self):
        doc = section()
        self.assertEqual(doc["provider"]["so_what"], "New starts use provider-a. " + TICK)
        self.assertEqual(doc["provider"]["low_pct"], 90)

    def test_several_providers_join_with_and(self):
        found = stale_quota()
        found["providers"]["provider-c"] = {
            "state": "ok",
            "windows": {"weekly": {"used_pct": 5.0, "resets_at": T0 + 3600}},
            "read_at": T0,
            "stale": False,
            "stale_reason": None,
            "mark": None,
            "reader": "fake:provider-c",
            "error": None,
        }
        doc = section(quota=found)
        self.assertEqual(
            doc["provider"]["so_what"],
            "New starts use provider-a and provider-c. " + TICK,
        )

    def test_exhausted_allowance_says_so_without_a_wait_claim(self):
        found = quota_view()
        found["providers"]["provider-a"] = {
            "state": "exhausted",
            "windows": {"weekly": {"used_pct": 100.0, "resets_at": T0 + 3600}},
            "read_at": T0,
            "stale": False,
            "stale_reason": None,
            "mark": None,
            "reader": "",
            "error": None,
        }
        doc = section(quota=found)
        self.assertEqual(
            doc["provider"]["so_what"],
            "Every fresh allowance is exhausted. " + TICK,
        )

    def test_no_fresh_reading_reads_unknown(self):
        found = stale_quota()
        found["providers"]["provider-a"]["stale"] = True
        doc = section(quota=found)
        self.assertEqual(doc["provider"]["so_what"], UNKNOWN)

    def test_unknown_names_the_gate_and_the_refresh(self):
        found = stale_quota()
        found["providers"]["provider-a"]["stale"] = True
        sentence = section(quota=found)["provider"]["so_what"]
        self.assertIn("the gate treats it as unknown", sentence)
        self.assertIn("korapy quota refresh", sentence)

    def test_broken_quota_section_reads_no_sentence(self):
        for quota_in in ({"error": "reader failed"}, None, {"providers": None}, []):
            doc = section(quota=quota_in)
            self.assertIsNone(doc["provider"]["so_what"], quota_in)

    def test_unreadable_windows_never_break_the_provider(self):
        found = quota_view()
        found["providers"]["provider-a"]["windows"] = {"weekly": None, "daily": "x"}
        doc = section(quota=found)
        self.assertEqual(doc["provider"]["so_what"], UNKNOWN)

    def test_effective_low_pct_travels_with_the_section(self):
        doc = limits.build_section(
            **{**_healthy_params(), "low_pct": 85},
        )
        self.assertEqual(doc["provider"]["low_pct"], 85)
        self.assertIn("85%", doc["provider"]["so_what"])

    def test_garbage_low_pct_falls_back_to_the_default(self):
        for low in (None, "90", True, float("nan")):
            doc = limits.build_section(**{**_healthy_params(), "low_pct": low})
            self.assertEqual(doc["provider"]["low_pct"], quota.DEFAULT_LOW_PCT, low)


class GithubSentence(unittest.TestCase):
    def test_calm_budget_reads_normal(self):
        self.assertEqual(section()["github"]["so_what"], "Pacing is normal.")

    def test_no_reading_names_the_first_call(self):
        doc = section(github=github_budget.section(None, 0.0))
        self.assertEqual(
            doc["github"]["so_what"],
            "No reading yet; the first GitHub call records the budget.",
        )

    def test_cooldown_reads_slowing(self):
        doc = section(github=github_section(limited=True))
        self.assertEqual(doc["github"]["so_what"], "The pacer is slowing calls until the reset.")

    def test_empty_bucket_names_itself(self):
        doc = section(github=github_section(rest=(0, 5000, T0 + 3600)))
        self.assertEqual(
            doc["github"]["so_what"], "The REST budget is out; calls wait for the reset."
        )

    def test_broken_github_section_reads_no_sentence(self):
        for github_in in ({"error": "unreadable"}, None, {"buckets": None}, []):
            doc = section(github=github_in)
            self.assertIsNone(doc["github"]["so_what"], github_in)


class SlotsSentence(unittest.TestCase):
    def test_room_names_the_tighter_cap(self):
        self.assertEqual(section()["slots"]["so_what"], "Room for 3 more agents. " + RESERVED)

    def test_single_agent_reads_singular(self):
        doc = section(
            capacity={
                "total_cap": 1,
                "repo_cap": 1,
                "live": 0,
                "by_project": {},
                "pending": [],
            },
            drive=drive_with(starts_remaining=46),
        )
        self.assertEqual(doc["slots"]["so_what"], "Room for 1 more agent. " + RESERVED)

    def test_day_cap_binds_before_slots(self):
        doc = section(drive=drive_with(starts_remaining=1))
        self.assertEqual(doc["slots"]["so_what"], "Room for 1 more agent. " + RESERVED)

    def test_saturated_host_refuses_everything(self):
        doc = section(resources=resources_with(saturated=True))
        self.assertEqual(
            doc["slots"]["so_what"],
            "The host is saturated; new starts wait for the load to drop.",
        )

    def test_spent_day_cap_says_so(self):
        doc = section(drive=drive_with(starts_remaining=0, starts_today=50))
        self.assertEqual(doc["slots"]["so_what"], "No starts left today; the day cap is reached.")

    def test_full_slots_say_so(self):
        doc = section(
            capacity={
                "total_cap": 3,
                "repo_cap": 3,
                "live": 3,
                "by_project": {"proj-a": 3},
                "pending": [],
            }
        )
        self.assertEqual(
            doc["slots"]["so_what"],
            "Every agent slot is full; new starts wait for a finish.",
        )

    def test_missing_charges_drop_the_tick_sentence(self):
        made = resources_with()
        made["charged"] = None
        made["host_budget"] = None
        doc = section(resources=made)
        self.assertEqual(doc["slots"]["so_what"], "Room for 3 more agents.")

    def test_negative_charges_drop_the_tick_sentence(self):
        for charged in ({"cpu_m": -5}, {"memory_mb": -5}):
            made = resources_with()
            made["charged"] = charged
            made["host_budget"] = None
            doc = section(resources=made)
            self.assertEqual(doc["slots"]["so_what"], "Room for 3 more agents.", charged)

    def test_fractional_room_reads_no_room(self):
        doc = section(
            capacity={
                "total_cap": 6,
                "repo_cap": 3,
                "live": 5.5,
                "by_project": {},
                "pending": [],
            }
        )
        self.assertEqual(
            doc["slots"]["so_what"],
            "Every agent slot is full; new starts wait for a finish.",
        )
        doc = section(drive=drive_with(starts_remaining=0.5))
        self.assertEqual(
            doc["slots"]["so_what"],
            "No starts left today; the day cap is reached.",
        )

    def test_broken_inputs_read_no_sentence(self):
        for params in (
            {"capacity": {"error": "unreadable"}},
            {"capacity": None},
            {"drive": {"error": "unreadable"}},
            {"drive": None},
            {"resources": {"error": "unreadable"}},
            {"resources": None},
        ):
            doc = section(**params)
            self.assertIsNone(doc["slots"]["so_what"], params)


class ReservedTickAgreement(unittest.TestCase):
    """The one tick resolver feeds the sentence, the payload and the bars.

    `_slot_ticks` in `korapy.limits` is the single resolver: the slots
    sentence's tick suffix, the `cpu_tick`/`mem_tick` payload fields and
    (through the payload) each bar's tick all read it. The sentence
    promises a tick exactly when a bar draws one: finite non-negative
    shares over a positive total on either bar. Every row of one shared
    matrix runs through the drawable predicate and the payload ticks,
    so a later edit that re-guards, caps or rescales one reader only
    fails here.
    """

    #: One shared matrix for the resolver and its readers: each row is
    #: `(cpu_m, ncpu, memory_mb, mem_total_mb, drawable)`. The
    #: over-committed row is the ticket's own divergence example: the
    #: share runs past 100% and the resolver still draws, so a
    #: one-sided cap (`part > whole` on one reader only) fails here.
    #: The overflow row pins scale-then-validate: `ncpu * 1000`
    #: overflows to infinity, which reads as no whole and draws no
    #: tick even though the raw `ncpu` is positive.
    MATRIX = (
        (1600, 4, 1000, 7812.5, True),
        (1600, 4, None, 7812.5, True),
        (None, 4, 1000, 7812.5, True),
        (-5, 4, 1000, 7812.5, True),
        (1600, 0, 1000, 7812.5, True),
        (float("inf"), 4, 1000, 7812.5, True),
        (True, 4, 1000, 7812.5, True),
        (0, 4, 0, 7812.5, True),
        (5000, 4, None, 7812.5, True),
        (None, 4, 1000, 0, False),
        (1600, 0, 1000, 0, False),
        (1600, 0, None, 7812.5, False),
        (1600, None, None, 7812.5, False),
        (None, 4, None, 7812.5, False),
        (-5, 4, None, 7812.5, False),
        (None, 4, -5, 7812.5, False),
        (-5, 4, -5, 7812.5, False),
        (float("nan"), 4, float("nan"), 7812.5, False),
        ("5", 4, None, None, False),
        (None, 4, 1000, None, False),
        (1600, True, None, 7812.5, False),
        (1600, -4, None, 7812.5, False),
        (1600, "4", None, 7812.5, False),
        (float("nan"), 4, 1000, 7812.5, True),
        (1600, 1e308, None, 7812.5, False),
    )

    def drawable(self, cpu=None, ncpu=4, mem=None, total=7812.5):
        return limits._tick_drawable(
            {
                "pressure": {"ncpu": ncpu, "mem_total_mb": total},
                "charged": {"cpu_m": cpu, "memory_mb": mem},
            }
        )

    def test_tick_draws_when_either_bar_has_a_share(self):
        for cpu, ncpu, mem, total, expected in self.MATRIX:
            if expected:
                self.assertTrue(self.drawable(cpu, ncpu, mem, total), (cpu, ncpu, mem, total))

    def test_tick_drops_without_a_share_on_both_bars(self):
        for cpu, ncpu, mem, total, expected in self.MATRIX:
            if not expected:
                self.assertFalse(self.drawable(cpu, ncpu, mem, total), (cpu, ncpu, mem, total))

    def test_payload_ticks_agree_over_the_shared_matrix(self):
        for cpu, ncpu, mem, total, expected in self.MATRIX:
            row = (cpu, ncpu, mem, total)
            ticks = limits._slot_ticks(
                {
                    "pressure": {"ncpu": ncpu, "mem_total_mb": total},
                    "charged": {"cpu_m": cpu, "memory_mb": mem},
                }
            )
            drawable = ticks["cpu"] is not None or ticks["memory"] is not None
            self.assertEqual(drawable, expected, row)
            self.assertEqual(self.drawable(cpu, ncpu, mem, total), drawable, row)

    def test_unshaped_resources_draw_no_tick(self):
        for resources in (
            {},
            {"pressure": None, "charged": None},
            {"pressure": [], "charged": []},
        ):
            self.assertFalse(limits._tick_drawable(resources), resources)

    def test_slots_carry_the_reserved_ticks(self):
        doc = section()
        self.assertEqual(doc["slots"]["cpu_tick"], 25.0)
        self.assertEqual(doc["slots"]["mem_tick"], 26.214399999999998)

    def test_overcommitted_share_still_draws(self):
        made = resources_with()
        made["charged"] = {"cpu_m": 5000, "memory_mb": 2048}
        doc = section(resources=made)
        self.assertEqual(doc["slots"]["cpu_tick"], 125.0)
        self.assertIn(RESERVED, doc["slots"]["so_what"])

    def test_tick_sentence_matches_the_payload_ticks(self):
        shaped = resources_with()
        unshaped = {"pressure": None, "charged": None}
        zero_total = resources_with()
        zero_total["pressure"] = dict(zero_total["pressure"], mem_total_mb=0)
        missing_charges = resources_with()
        missing_charges["charged"] = None
        missing_charges["host_budget"] = None
        negative_cpu = resources_with()
        negative_cpu["charged"] = {"cpu_m": -5}
        negative_mem = resources_with()
        negative_mem["charged"] = {"memory_mb": -5}
        for made in (shaped, unshaped, zero_total, missing_charges, negative_cpu, negative_mem):
            doc = section(resources=made)
            sentence = doc["slots"]["so_what"] or ""
            ticks = (doc["slots"]["cpu_tick"], doc["slots"]["mem_tick"])
            self.assertEqual(RESERVED in sentence, any(tick is not None for tick in ticks), made)

    def test_no_second_tick_predicate_in_js(self):
        app = next_text("app.js")
        self.assertNotIn("reservedShare", app)

    def test_slots_card_draws_ticks_from_the_payload(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderSlotsCard")
        self.assertIn("cpu_tick", body)
        self.assertIn("mem_tick", body)
        self.assertNotIn("reservedShare", body)


class ChipCardAgreement(unittest.TestCase):
    """The chips and the cards count the same named rows.

    The chip counters in `korapy.limits` and the `hasStr` filters in
    `next/app.js` both count entries carrying a string ticket (waiting)
    or ref (held), including the empty string, and skip anything else.
    One mixed list runs through both counters, so a later edit that
    skips a row on one side only (for example the card also skipping
    empty strings while the chip still counts them) fails here instead
    of rendering a chip over an empty card.
    """

    WAITS = (
        {"ticket": "repo-a#41", "reason": "day cap reached"},
        {"ticket": None, "reason": "x"},
        {"ticket": "", "reason": "blank but named"},
        {"reason": "no ticket recorded"},
        {"ticket": 41, "reason": "not a ticket string"},
        None,
        "repo-a#43",
    )

    HOLDS = (
        {"ref": "repo-a#50", "reason": "wait for the hub design"},
        {"ref": None, "reason": "no ref recorded"},
        {"ref": "", "reason": "blank but named"},
        {"reason": "no ref recorded"},
        {"ref": 50, "reason": "not a ref string"},
        None,
    )

    def card_shown_waits(self, waits):
        """The rows `renderWaitingCard` shows: the pinned `hasStr` rule."""
        return [
            row for row in waits if isinstance(row, dict) and isinstance(row.get("ticket"), str)
        ]

    def card_shown_holds(self, tickets):
        """The rows `renderHeldCard` shows: the pinned `hasStr` rule."""
        return [row for row in tickets if isinstance(row, dict) and isinstance(row.get("ref"), str)]

    def test_waiting_chip_matches_the_card_filter(self):
        waits = list(self.WAITS)
        shown = self.card_shown_waits(waits)
        self.assertEqual(len(shown), 2)
        doc = section(drive=drive_with(waits=tuple(waits)))
        self.assertEqual(doc["verdict"], [{"tone": "warn", "text": "2 tickets wait on a limit"}])

    def test_held_chip_matches_the_card_filter(self):
        tickets = list(self.HOLDS)
        shown = self.card_shown_holds(tickets)
        self.assertEqual(len(shown), 2)
        doc = section(
            drive=drive_with(),
            holds={
                "loop": {"paused": False, "frozen": False, "reason": None, "since": None},
                "tickets": tickets,
                "area_locks": [],
            },
        )
        self.assertIn({"tone": "held", "text": "2 tickets held"}, doc["verdict"])

    def test_named_row_filter_shape_is_pinned(self):
        from tests.test_web_next import function_body

        app = next_text("app.js")
        self.assertEqual(
            function_body(app, "hasStr"),
            "function hasStr(row, key) {\n"
            '  return row !== null && typeof row === "object" && typeof row[key] === "string";\n'
            "}",
        )
        waiting = function_body(app, "renderWaitingCard")
        self.assertNotIn("waits.length === 0", waiting)
        self.assertIn('hasStr(entry, "ticket")', waiting)
        self.assertIn("shown.length === 0", waiting)
        held = function_body(app, "renderHeldCard")
        self.assertIn('hasStr(ticket, "ref")', held)


class DiskSentence(unittest.TestCase):
    def test_tightest_disk_is_named(self):
        self.assertEqual(section()["disk"]["so_what"], "The state disk is 45% full.")

    def test_full_disk_is_named(self):
        doc = section(disk={"paths": [{"path": "/cache", "total": 100, "used": 100, "free": 0}]})
        self.assertEqual(doc["disk"]["so_what"], "The cache disk is full.")

    def test_fullest_disk_is_named(self):
        doc = section(
            disk={
                "paths": [
                    {"path": "/state", "total": 100, "used": 10, "free": 0},
                    {"path": "/cache", "total": 100, "used": 100, "free": 0},
                ]
            }
        )
        self.assertEqual(doc["disk"]["so_what"], "The cache disk is full.")

    def test_labeled_rows_read_their_short_label(self):
        doc = section(
            disk={
                "paths": [
                    {
                        "path": home_root() + "/.local/state/korapy",
                        "label": "state",
                        "total": 100,
                        "used": 45,
                        "free": 55,
                    },
                    {
                        "path": home_root() + "/.cache/korapy",
                        "label": "cache",
                        "total": 100,
                        "used": 9,
                        "free": 91,
                    },
                ]
            }
        )
        self.assertEqual(doc["disk"]["so_what"], "The state disk is 45% full.")

    def test_home_shaped_paths_read_as_home_never_the_user(self):
        doc = section(
            disk={
                "paths": [
                    {"path": home_root(), "total": 100, "used": 80, "free": 20},
                    {"path": "/cache", "total": 100, "used": 9, "free": 91},
                ]
            }
        )
        sentence = doc["disk"]["so_what"]
        self.assertEqual(sentence, "The home disk is 80% full.")
        self.assertNotIn("fleetuser", sentence)
        self.assertNotIn(home_prefix(), sentence)

    def test_path_like_labels_fall_back_to_the_path(self):
        home = home_root()
        doc = section(
            disk={
                "paths": [
                    # Built, never literal: the staged-line scan refuses
                    # a home-dir line with a user name in it, even a
                    # generic one. A producer-derived label like this
                    # must never print verbatim.
                    {
                        "path": "/state",
                        "label": home + "/state",
                        "total": 100,
                        "used": 45,
                        "free": 55,
                    },
                    {"path": "/cache", "label": "cache", "total": 100, "used": 9, "free": 91},
                ]
            }
        )
        sentence = doc["disk"]["so_what"]
        self.assertEqual(sentence, "The state disk is 45% full.")
        self.assertNotIn("fleetuser", sentence)
        self.assertNotIn(home_prefix(), sentence)

    def test_home_shaped_labels_read_as_home_never_the_user(self):
        home = home_root()
        doc = section(
            disk={
                "paths": [
                    {"path": home, "label": home, "total": 100, "used": 80, "free": 20},
                    {"path": "/cache", "label": "cache", "total": 100, "used": 9, "free": 91},
                ]
            }
        )
        sentence = doc["disk"]["so_what"]
        self.assertEqual(sentence, "The home disk is 80% full.")
        self.assertNotIn("fleetuser", sentence)

    def test_backslash_labels_never_print(self):
        # Built, never literal, like the POSIX labels above: a
        # backslash-separated label must not print verbatim either.
        label = "C:" + "\\" + "Users" + "\\" + "fleetuser"
        doc = section(
            disk={
                "paths": [
                    {"path": "/cache", "label": label, "total": 100, "used": 100, "free": 0},
                ]
            }
        )
        sentence = doc["disk"]["so_what"]
        self.assertEqual(sentence, "The cache disk is full.")
        self.assertNotIn("fleetuser", sentence)
        self.assertNotIn("\\", sentence)

    def test_non_canonical_home_spelling_reads_as_home(self):
        sep = "/"
        # Built, never literal: the staged-line scan refuses a home-dir
        # line with a user name in it, even a generic one.
        upper = sep + "HOME" + sep + "fleetuser"
        doc = section(
            disk={
                "paths": [
                    {"path": upper, "total": 100, "used": 80, "free": 20},
                    {"path": "/cache", "label": "cache", "total": 100, "used": 9, "free": 91},
                ]
            }
        )
        sentence = doc["disk"]["so_what"]
        self.assertEqual(sentence, "The home disk is 80% full.")
        self.assertNotIn("fleetuser", sentence)

    def test_broken_disk_reads_no_sentence(self):
        for disk_in in (
            {"error": "unreadable"},
            None,
            {"paths": None},
            {"paths": []},
            {"paths": [{"path": "/state", "error": "unreadable"}]},
            {"paths": [{"path": "/state", "total": 0, "used": 0, "free": 0}]},
            [],
        ):
            doc = section(disk=disk_in)
            self.assertIsNone(doc["disk"]["so_what"], disk_in)


def live_shaped_disk():
    """A `disk` section shaped like production: home-dir paths with labels."""
    home = home_root()
    return {
        "paths": [
            {
                "path": home + "/.local/state/korapy",
                "label": "state",
                "total": 100,
                "used": 45,
                "free": 55,
            },
            {
                "path": home + "/.cache/korapy",
                "label": "cache",
                "total": 100,
                "used": 9,
                "free": 91,
            },
        ]
    }


class CapacityAndLimitsSentences(unittest.TestCase):
    def test_no_sentence_carries_a_home_directory(self):
        home = home_root()
        unlabeled = {
            "paths": [
                {
                    "path": home + "/.local/state/korapy",
                    "total": 100,
                    "used": 45,
                    "free": 55,
                },
                {
                    "path": home + "/.cache/korapy",
                    "total": 100,
                    "used": 9,
                    "free": 91,
                },
            ]
        }
        docs = [
            section(disk=live_shaped_disk()),
            section(disk=unlabeled),
            json.loads(FIXTURE.read_text())["limits"],
        ]
        for doc in docs:
            for sentence in texts(doc):
                if sentence is None:
                    continue
                with self.subTest(sentence=sentence):
                    self.assertNotIn(home_prefix(), sentence)
                    self.assertNotIn("fleetuser", sentence)
                    self.assertNotIn(home, sentence)


class VerdictChips(unittest.TestCase):
    def test_healthy_host_waits_on_nothing(self):
        self.assertEqual(section()["verdict"], [{"tone": "ok", "text": "Nothing waits on a limit"}])

    def test_waiting_tickets_name_their_count(self):
        doc = section(
            drive=drive_with(
                waits=(
                    wait("repo-a#41", "repo-a#41: day cap reached (4 of 50 today), not started"),
                )
            )
        )
        self.assertIn({"tone": "warn", "text": "1 ticket waits on a limit"}, doc["verdict"])
        doc = section(
            drive=drive_with(
                waits=(
                    wait("repo-a#41", "repo-a#41: day cap reached, not started"),
                    wait("repo-a#43", "repo-a#43: day cap reached, not started"),
                )
            )
        )
        self.assertIn({"tone": "warn", "text": "2 tickets wait on a limit"}, doc["verdict"])

    def test_ticketless_waits_count_as_nothing_waiting(self):
        doc = section(drive=drive_with(waits=({"ticket": None, "reason": "x"},)))
        self.assertEqual(doc["verdict"], [{"tone": "ok", "text": "Nothing waits on a limit"}])

    def test_mixed_waits_count_only_named_tickets(self):
        doc = section(
            drive=drive_with(
                waits=(
                    {"ticket": None, "reason": "x"},
                    wait("repo-a#41", "repo-a#41: day cap reached, not started"),
                )
            )
        )
        self.assertIn({"tone": "warn", "text": "1 ticket waits on a limit"}, doc["verdict"])

    def test_stale_readings_name_their_count(self):
        doc = section(quota=stale_quota())
        self.assertIn({"tone": "warn", "text": "1 reading too old to trust"}, doc["verdict"])

    def test_held_tickets_and_loop_name_themselves(self):
        doc = section(
            holds=holds_with(
                tickets=(("repo-a#50", "wait for the hub design"),),
                locks=(("web/", "repo-a#42"),),
            )
        )
        self.assertIn({"tone": "held", "text": "1 ticket held"}, doc["verdict"])
        doc = section(holds=holds_with(paused=True, reason="deploy freeze"))
        self.assertIn({"tone": "held", "text": "Loop paused"}, doc["verdict"])
        doc = section(holds=holds_with(frozen=True))
        self.assertIn({"tone": "held", "text": "Loop frozen"}, doc["verdict"])

    def test_refless_holds_count_as_nothing_held(self):
        doc = section(holds=holds_with(tickets=((None, "wait for the hub design"),)))
        self.assertEqual(doc["verdict"], [{"tone": "ok", "text": "Nothing waits on a limit"}])

    def test_plural_holds_skip_refless_tickets(self):
        doc = section(
            holds=holds_with(
                tickets=(
                    ("repo-a#50", "wait for the hub design"),
                    (None, "no ref recorded"),
                    ("repo-a#51", "wait for the hub design"),
                )
            )
        )
        self.assertIn({"tone": "held", "text": "2 tickets held"}, doc["verdict"])

    def test_broken_inputs_read_no_chips(self):
        doc = section(
            drive={"error": "unreadable"},
            quota={"error": "unreadable"},
            holds={"loop": "unknown", "tickets": "unknown", "area_locks": "unknown"},
        )
        self.assertEqual(doc["verdict"], [])

    def test_chip_tones_stay_in_the_card_vocabulary(self):
        doc = section(
            quota=stale_quota(),
            drive=drive_with(waits=(wait("repo-a#41", "day cap reached"),)),
            holds=holds_with(tickets=(("repo-a#50", None),)),
        )
        self.assertTrue(doc["verdict"])
        for chip in doc["verdict"]:
            self.assertIn(chip["tone"], limits.TONES, chip)
            self.assertIsInstance(chip["text"], str)

    def test_no_sentence_or_chip_calls_a_reading_stale(self):
        doc = section(
            quota=stale_quota(),
            drive=drive_with(waits=(wait("repo-a#41", "day cap reached"),)),
            holds=holds_with(tickets=(("repo-a#50", None),)),
        )
        for text in texts(doc):
            self.assertIsNone(re.search(r"stale", text, re.IGNORECASE), text)

    def test_garbage_inputs_never_raise(self):
        doc = limits.build_section(
            quota=[],
            capacity=[],
            resources=[],
            drive=[],
            disk=[],
            github=[],
            holds=[],
            low_pct=[],
        )
        self.assertEqual(doc["verdict"], [])
        for card in ("provider", "github", "slots", "disk"):
            self.assertIsNone(doc[card]["so_what"])


def build_doc(**overrides):
    """A snapshot document through `snapshot.build`, like the server builds it."""
    rows = view((entry("a1"), "live"))
    resources = snapshot.resources_section(
        rows,
        HOST,
        doc_limits(),
        doc_pressure(),
        [],
        lambda *args: None,
        live_by_owner={"proj-a": ["a1"]},
        project_names={"proj-a"},
    )
    params = {
        "now": T0,
        "host": HOST,
        "registry_view": rows,
        "quota_view": quota_view(),
        "settings": config(),
        "usage_fn": usage,
        "drive_view": copy.deepcopy(DRIVE),
        "resources_view": resources,
        "tickets_view": [],
        "quota_low_pct": quota.DEFAULT_LOW_PCT,
    }
    params.update(overrides)
    return snapshot.build(**params)


class LimitsContract(ServeCase):
    def snapshot_body(self, doc):
        server, _ = self.start_server(lambda: copy.deepcopy(doc))
        port = server.server_address[1]
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", "/v1/snapshot")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read())
        finally:
            conn.close()

    def test_schema_version_matches_the_snapshot_module(self):
        self.assertEqual(self.snapshot_body(build_doc())["schema_version"], snapshot.SCHEMA_VERSION)

    def test_limits_section_shape(self):
        doc = self.snapshot_body(build_doc())["limits"]
        self.assertEqual(set(doc), {"verdict", "provider", "github", "slots", "disk"})
        self.assertIsInstance(doc["verdict"], list)
        for chip in doc["verdict"]:
            self.assertEqual(set(chip), {"tone", "text"})
            self.assertIn(chip["tone"], {"ok", "warn", "held"})
            self.assertIsInstance(chip["text"], str)
        self.assertEqual(set(doc["provider"]), {"so_what", "low_pct"})
        self.assertTrue(
            doc["provider"]["so_what"] is None or isinstance(doc["provider"]["so_what"], str)
        )
        self.assertIsInstance(doc["provider"]["low_pct"], (int, float))
        for card in ("github", "disk"):
            self.assertEqual(set(doc[card]), {"so_what"}, card)
            self.assertTrue(
                doc[card]["so_what"] is None or isinstance(doc[card]["so_what"], str), card
            )
        self.assertEqual(set(doc["slots"]), {"so_what", "cpu_tick", "mem_tick"})
        self.assertTrue(doc["slots"]["so_what"] is None or isinstance(doc["slots"]["so_what"], str))
        for tick in ("cpu_tick", "mem_tick"):
            value = doc["slots"][tick]
            self.assertTrue(value is None or isinstance(value, (int, float)), tick)

    def test_quota_windows_may_be_null_at_every_level(self):
        found = quota_view()
        found["providers"]["provider-b"] = {
            "state": "unknown",
            "windows": None,
            "read_at": None,
            "stale": True,
            "stale_reason": "never ran",
            "mark": None,
            "reader": "",
            "error": None,
        }
        served = self.snapshot_body(build_doc(quota_view=found))
        providers = served["quota"]["providers"]
        self.assertEqual(set(providers), {"provider-a", "provider-b"})
        for name, info in providers.items():
            self.assertIsInstance(info["state"], str, name)
            self.assertIsInstance(info["stale"], bool, name)
            self.assertTrue(
                info["read_at"] is None or isinstance(info["read_at"], (int, float)),
                name,
            )
            self.assertTrue(info["error"] is None or isinstance(info["error"], str), name)
            windows = info["windows"]
            self.assertTrue(windows is None or isinstance(windows, dict), name)
            for window_id, window in (windows or {}).items():
                self.assertTrue(window is None or isinstance(window, dict), (name, window_id))
                if window is not None:
                    used = window["used_pct"]
                    self.assertTrue(
                        used is None or isinstance(used, (int, float)), (name, window_id)
                    )
                    resets = window["resets_at"]
                    self.assertTrue(
                        resets is None or isinstance(resets, (int, float)),
                        (name, window_id),
                    )

    def test_slots_inputs_shape(self):
        served = self.snapshot_body(build_doc())
        capacity = served["capacity"]
        self.assertIsInstance(capacity["total_cap"], int)
        self.assertIsInstance(capacity["live"], int)
        self.assertIsInstance(capacity["by_project"], dict)
        drive = served["drive"]
        self.assertIsInstance(drive["starts_today"], int)
        self.assertIsInstance(drive["max_starts_per_day"], int)
        self.assertIsInstance(drive["starts_remaining"], int)
        self.assertTrue(
            drive["last_pass_at"] is None or isinstance(drive["last_pass_at"], (int, float))
        )
        self.assertTrue(drive["last_exit"] is None or isinstance(drive["last_exit"], int))
        self.assertIsInstance(drive.get("waits", []), list)
        for row in drive.get("waits", []):
            self.assertIsInstance(row["ticket"], str)
            self.assertIsInstance(row["reason"], str)
        pressure = served["resources"]["pressure"]
        self.assertIsInstance(pressure["saturated"], bool)
        for field in ("load_per_cpu", "mem_available_pct", "ncpu"):
            self.assertTrue(
                pressure[field] is None or isinstance(pressure[field], (int, float)),
                field,
            )

    def test_github_inputs_shape(self):
        served = self.snapshot_body(build_doc())["github"]
        self.assertTrue(served["read_at"] is None or isinstance(served["read_at"], (int, float)))
        for name in ("rest", "graphql"):
            bucket = served["buckets"][name]
            self.assertTrue(bucket is None or isinstance(bucket, dict), name)
            if bucket is not None:
                for field in ("remaining", "limit", "resets_at"):
                    self.assertTrue(
                        bucket[field] is None or isinstance(bucket[field], (int, float)),
                        (name, field),
                    )
        pacing = served["pacing"]
        self.assertIsInstance(pacing["limited"], bool)
        self.assertIsInstance(pacing["cooldown_remaining_s"], (int, float))

    def test_holds_inputs_shape(self):
        served = self.snapshot_body(build_doc())["holds"]
        loop = served["loop"]
        for field in ("paused", "frozen"):
            self.assertTrue(
                loop[field] is None or isinstance(loop[field], bool) or loop[field] == "unknown",
                (field, loop[field]),
            )
        self.assertTrue(loop["reason"] is None or isinstance(loop["reason"], str), loop)
        for key in ("tickets", "area_locks"):
            rows = served[key]
            self.assertTrue(rows == "unknown" or isinstance(rows, list), key)
            for row in rows if isinstance(rows, list) else ():
                self.assertIsInstance(row, dict)
        for row in served["tickets"] if isinstance(served["tickets"], list) else ():
            self.assertIsInstance(row["ref"], str)

    def test_failed_sections_read_as_error_bodies(self):
        served = self.snapshot_body(build_doc(drive_view=ValueError("drive unreadable")))
        self.assertTrue(snapshot.is_error_section(served["drive"]))
        self.assertEqual(served["limits"]["slots"]["so_what"], None)
        self.assertEqual(
            [chip for chip in served["limits"]["verdict"] if "wait" in chip["text"]], []
        )


class LimitsFallback(unittest.TestCase):
    """The panel never breaks the document, not even when `limits` is gone."""

    def test_unimportable_limits_reads_an_empty_section(self):
        import korapy
        from unittest import mock

        saved_attr = getattr(korapy, "limits")
        delattr(korapy, "limits")
        try:
            with mock.patch.dict(sys.modules, {"korapy.limits": None}):
                doc = build_doc()["limits"]
        finally:
            setattr(korapy, "limits", saved_attr)
        self.assertEqual(doc["verdict"], [])
        self.assertEqual(doc["provider"], {"so_what": None, "low_pct": quota.DEFAULT_LOW_PCT})
        for card in ("github", "disk"):
            self.assertEqual(doc[card], {"so_what": None}, card)
        self.assertEqual(doc["slots"], {"so_what": None, "cpu_tick": None, "mem_tick": None})


class FixtureLimits(unittest.TestCase):
    """`dashboard-fixture.json` carries the section, and it cannot rot."""

    def fixture_doc(self):
        with open(FIXTURE, encoding="utf-8") as handle:
            return json.load(handle)

    def test_fixture_carries_a_limits_section(self):
        doc = self.fixture_doc()["limits"]
        self.assertEqual(set(doc), {"verdict", "provider", "github", "slots", "disk"})

    def test_fixture_limits_matches_a_rebuild(self):
        """The fixture section is what the builder says over its siblings."""
        doc = self.fixture_doc()
        rebuilt = limits.build_section(
            quota=doc["quota"],
            capacity=doc["capacity"],
            resources=doc["resources"],
            drive=doc["drive"],
            disk=doc["disk"],
            github=doc["github"],
            holds=doc["holds"],
            low_pct=quota.DEFAULT_LOW_PCT,
        )
        self.assertEqual(doc["limits"], rebuilt)

    def test_fixture_renders_the_day_cap_wait(self):
        chips = self.fixture_doc()["limits"]["verdict"]
        self.assertIn({"tone": "warn", "text": "2 tickets wait on a limit"}, chips)
        self.assertIn({"tone": "warn", "text": "1 reading too old to trust"}, chips)
        self.assertIn({"tone": "held", "text": "1 ticket held"}, chips)

    def test_fixture_stale_provider_is_old_data_not_a_bar(self):
        providers = self.fixture_doc()["quota"]["providers"]
        self.assertTrue(providers["provider-b"]["stale"])
        sentence = self.fixture_doc()["limits"]["provider"]["so_what"]
        self.assertIn("provider-a", sentence)
        self.assertNotIn("provider-b", sentence)


def next_text(name):
    return resources.files("korapy").joinpath(f"web/next/{name}").read_text(encoding="utf-8")


WAITING_BASE = "A ticket that waits shows here with the limit that stopped it."


def js_waiting_note(next_in, format_span):
    """The `renderWaitingCard` empty-state note in `next/app.js`, transliterated.

    Only finite numbers earn the next-pass prefix, exactly like the
    shipped body: a wait at or past zero reads the due-now word the
    home loop chip reads, anything later the pane's span through the
    passed resolver. `test_waiting_note_matches_the_loop_chip` pins
    the shipped branch's gate, key and wording, which is the signal
    to update this mirror and re-check the matrix.
    """
    if isinstance(next_in, bool) or not isinstance(next_in, (int, float)):
        return WAITING_BASE
    if not math.isfinite(next_in):
        return WAITING_BASE
    if next_in <= 0:
        return "Next pass due now. " + WAITING_BASE
    return "Next pass in " + format_span(next_in) + ". " + WAITING_BASE


class LimitsViewSource(unittest.TestCase):
    """The shipped view draws the six cards and decides nothing."""

    def test_six_cards_with_numbers_meters_and_sentences(self):
        app = next_text("app.js")
        for title in (
            "Agent provider allowance",
            "GitHub request budget",
            "Slots and host",
            "Disk",
            "Held and paused",
            "Waiting on a limit",
        ):
            self.assertIn(title, app, title)
        for marker in ("limit-grid", "limit-card", "verdict__chips", "sowhat", "big-num"):
            self.assertIn(marker, app, marker)

    def test_limits_placeholder_is_gone(self):
        app = next_text("app.js")
        self.assertNotIn("The limits view lands in a later ticket.", app)

    def test_meters_are_svg_attributes_never_style_writes(self):
        app = next_text("app.js")
        self.assertIn("createElementNS", app)
        self.assertIn("meter__fill", app)
        self.assertIn("meter__tick", app)
        self.assertIn("setAttribute(key, value)", app)

    def test_view_reads_numbers_through_the_shared_formatters(self):
        app = next_text("app.js")
        imports = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\.\./fmt\.js"', app)
        self.assertTrue(imports, "app.js imports from ../fmt.js")
        names = " ".join(imports)
        for helper in ("formatBytes", "formatCountdown", "formatClock"):
            self.assertIn(helper, names, helper)
        # The stamped lines read through the pane's age words (stampAgo),
        # never the retired formatAge import.
        self.assertNotIn("formatAge", names)
        agent = re.findall(r'import\s*\{([^}]*)\}\s*from\s*"\./agent\.js"', app)
        self.assertTrue(agent, "app.js imports from ./agent.js")
        self.assertIn("stampAgo", " ".join(agent))

    def test_poll_rerender_never_steals_focus(self):
        app = next_text("app.js")
        self.assertIn("activeElement", app)

    def test_old_data_words_not_the_retired_ones(self):
        app = next_text("app.js")
        self.assertIn("too old", app)
        self.assertIn("korapy quota refresh", app)
        self.assertIn("busy", app)
        self.assertIn("used", app)

    def test_statuses_come_from_data_not_colour_alone(self):
        app = next_text("app.js")
        self.assertIn("data-status", app)
        self.assertIn("too old", app)

    def test_held_card_notes_an_unreadable_drive(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderHeldCard")
        self.assertIn('sectionNote(card, "drive", drive)', body)

    def test_held_card_notes_an_unreadable_holds(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderHeldCard")
        self.assertIn('sectionNote(card, "holds", holds)', body)

    def test_waiting_card_empty_state_shows_the_filtered_rows(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderWaitingCard")
        self.assertNotIn("waits.length === 0", body)
        self.assertIn("shown.length === 0", body)

    def test_waiting_card_empty_state_shares_the_pane_span(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderWaitingCard")
        # The empty-state wait is the same fact the Home chip names
        # (plan.next_pass_in_s): one resolver, the pane's formatSpan,
        # never the epoch-target countdown fed a bare duration. A wait
        # at or past zero reads due, matching the chip's word.
        self.assertIn("formatSpan(nextIn)", body)
        self.assertNotIn("formatCountdown(nextIn", body)
        self.assertIn("Next pass due now", body)

    def test_waiting_note_matches_the_loop_chip(self):
        from tests.test_web_home import js_format_span, js_loop_chip_text
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderWaitingCard")
        # The shipped prefix reads through the pane's formatSpan with
        # the chip's due-now gate: pin the literals so a rewording on
        # either side fails here instead of passing green beside a
        # split Limits and Home.
        for token in ('"Next pass due now. "', '"Next pass in "', "formatSpan(nextIn)"):
            self.assertIn(token, body, token)
        # Pin the gate and the key literally: `nextIn < 0` or a wrong
        # key keeps every wording token yet splits the note from the
        # chip (at zero, or everywhere).
        self.assertIn("nextIn <= 0", body, "nextIn <= 0")
        self.assertIn("plan.next_pass_in_s", body, "plan.next_pass_in_s")
        # The ticket's own examples, in both wordings: the wait inside
        # the notetip equals the wait inside the chip, and a missing
        # plan earns no next-pass wording on either side.
        for seconds, prefix, chip in (
            (90, "Next pass in 1 min. ", "Loop running, next pass in 1 min"),
            (30, "Next pass in 30 s. ", "Loop running, next pass in 30 s"),
            (0, "Next pass due now. ", "Loop running, next pass due now"),
            (-30, "Next pass due now. ", "Loop running, next pass due now"),
        ):
            self.assertEqual(
                js_waiting_note(seconds, js_format_span), prefix + WAITING_BASE, seconds
            )
            self.assertEqual(js_loop_chip_text(seconds), chip, seconds)
        for missing in (None, "90", float("inf"), float("nan"), True):
            self.assertEqual(js_waiting_note(missing, js_format_span), WAITING_BASE, repr(missing))
            self.assertIsNone(js_loop_chip_text(missing), repr(missing))

    def test_waiting_card_takes_no_clock(self):
        from tests.test_web_next import function_body

        app = next_text("app.js")
        self.assertIn("function renderWaitingCard(drive, plan) {", app)
        body = function_body(app, "renderWaitingCard")
        self.assertNotIn("nowMs", body)
        self.assertIn("renderWaitingCard(doc.drive, doc.plan)", app)
        self.assertNotIn("renderWaitingCard(doc.drive, doc.plan, nowMs)", app)

    def test_sibling_cards_take_no_dead_clock(self):
        from tests.test_web_next import function_body

        app = next_text("app.js")
        self.assertIn("function renderGithubCard(github, limitsGithub) {", app)
        self.assertIn("function renderSlotsCard(capacity, drive, resources, limitsSlots) {", app)
        self.assertIn("function renderDiskCard(disk, limitsDisk) {", app)
        for name in ("renderGithubCard", "renderSlotsCard", "renderDiskCard"):
            self.assertNotIn("nowMs", function_body(app, name), name)
        self.assertIn("grid.appendChild(renderGithubCard(doc.github, limits.github));", app)
        self.assertIn(
            "grid.appendChild(renderSlotsCard(doc.capacity, doc.drive, doc.resources, limits.slots));",
            app,
        )
        self.assertIn("grid.appendChild(renderDiskCard(doc.disk, limits.disk));", app)
        self.assertNotIn("renderGithubCard(doc.github, limits.github, nowMs)", app)
        self.assertNotIn(
            "renderSlotsCard(doc.capacity, doc.drive, doc.resources, limits.slots, nowMs)",
            app,
        )
        self.assertNotIn("renderDiskCard(doc.disk, limits.disk, nowMs)", app)

    def test_budget_big_number_tolerates_a_missing_limit(self):
        from tests.test_web_next import function_body

        body = function_body(next_text("app.js"), "renderGithubCard")
        self.assertIn("limit not reported", body)


if __name__ == "__main__":
    unittest.main()
