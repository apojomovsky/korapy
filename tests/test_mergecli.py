"""`korapy merge` runs its forge on the agent share.

Merges are forge actions: they spend the reserve the loop's own reads
stop at, so a merge never naps behind bookkeeping reads. Both forge
shapes (the default runner and the budgeted one) are pinned end to
end: one public forge call into a recording bucket asserts
``AGENT_PRIORITY`` reaches ``acquire``.
"""

import unittest
from unittest import mock

from korapy import mergecli
from korapy.github import gh


class RecordingPacer:
    """A bucket double that records the class of every acquire."""

    def __init__(self):
        self.priorities = []

    def acquire(self, cost=gh.GRAPHQL_CALL_COST, resource=None, priority=None):
        self.priorities.append(priority)

    def cooldown(self, seconds):
        return None


class ProductionForgePriorityTest(unittest.TestCase):
    def drive(self, forge):
        pacer = RecordingPacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            with mock.patch.object(gh, "run", return_value="{}"):
                with mock.patch.object(gh, "_default_budget_s", return_value=0):
                    self.assertTrue(forge.repo_exists("acme/app"))
        return pacer.priorities

    def test_default_forge_draws_the_agent_share(self):
        self.assertEqual(self.drive(mergecli._production_forge()), [gh.AGENT_PRIORITY])

    def test_bounded_forge_draws_the_agent_share(self):
        self.assertEqual(self.drive(mergecli._production_forge(0)), [gh.AGENT_PRIORITY])


class ProductionForgeCallerTest(unittest.TestCase):
    """Both merge forge shapes tag their calls `merge`.

    The `korapy merge` verb's traffic must read apart from the drive
    loop's own reads in `gh-calls`, so the production runner threads
    the merge caller tag through the reset-wait retry.
    """

    def drive_caller(self, forge):
        seen = {}

        def recording(args, **kwargs):
            seen.update(kwargs)
            return "{}"

        pacer = RecordingPacer()
        with mock.patch.object(gh, "_pacer", return_value=pacer):
            with mock.patch.object(gh, "paced_run_with_reset_wait", side_effect=recording):
                with mock.patch.object(gh, "_default_budget_s", return_value=0):
                    self.assertTrue(forge.repo_exists("acme/app"))
        return seen.get("caller")

    def test_default_forge_tags_merge(self):
        self.assertEqual(self.drive_caller(mergecli._production_forge()), "merge")

    def test_bounded_forge_tags_merge(self):
        self.assertEqual(self.drive_caller(mergecli._production_forge(0)), "merge")


if __name__ == "__main__":
    unittest.main()
