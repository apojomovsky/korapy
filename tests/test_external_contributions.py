"""The outside-contribution exception lives word-for-word in `AGENTS.md`.

The Boundaries rule stays a refusal by default, with one narrow exception:
a maintainer names the PR or issue in the agent's own session, the agent
comments first, then acts, then reports. Like the board-stewardship
conformance test, this pins the sentences so a rewording fails loudly
instead of silently dropping the rule or the exception. The merge
reference states the refusal once in `docs/13-agent-ergonomics.md` and
points at `AGENTS.md`, so the doc check pins the pointer, not a copy.
Plain files only, no subprocess, no network.
"""

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

RULE = (
    "An agent never merges, reviews, comments on, labels, closes or works "
    "on a PR or issue from outside the maintainers, or any fork PR."
)

NAMING = (
    "An outside contribution is worked on only when a maintainer names "
    "that PR or issue in your own session. Naming one PR does not cover "
    "another."
)

COMMENT_FIRST = (
    "Then: comment first, saying plainly what you will do and why, "
    "then act, then report the result in a comment if it differs from "
    "what you said."
)

FORK_BRANCH = (
    "Change a fork PR only through ordinary commits on its head branch "
    "(a merge of the default branch, never a rebase or force push), "
    "and only when the PR allows maintainer edits."
)

NO_MERGE = (
    "Never merge it yourself: `korapy merge` refuses fork PRs, "
    "and a maintainer performs the final merge."
)

LABEL_NAMING = "Label and triage its issue only with the same explicit naming."

REASONS = (
    "A push to someone else's branch must be explained before it happens: "
    "the comment gives the author a chance to object, and the merge stays "
    "a human act."
)

AUTHORSHIP = (
    "A merged outside contribution keeps its author: the squash commit is "
    "authored by the contributor's GitHub identity (the no-reply address), "
    "the one exception to 'an account that is not the repository owner "
    "never appears', for authorship of merged contributions only."
)

MERGE_POINTER = "(AGENTS.md: external contributions are for maintainers)"


class ExternalContributionsTest(unittest.TestCase):
    def test_agents_rules_keep_the_refusal(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(RULE, text)

    def test_agents_rules_carry_the_naming_exception(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(NAMING, text)

    def test_agents_rules_carry_comment_first(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(COMMENT_FIRST, text)

    def test_agents_rules_carry_the_fork_branch_limit(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(FORK_BRANCH, text)

    def test_agents_rules_carry_no_self_merge(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(NO_MERGE, text)
        self.assertIn(LABEL_NAMING, text)

    def test_agents_rules_state_the_reasons(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(REASONS, text)

    def test_agents_rules_carry_the_authorship_exception(self):
        text = (REPO / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(AUTHORSHIP, text)

    def test_merge_reference_points_at_the_rule(self):
        text = (REPO / "docs" / "13-agent-ergonomics.md").read_text(encoding="utf-8")
        flat = re.sub(r"\s+", " ", text)
        self.assertIn(MERGE_POINTER, flat)


if __name__ == "__main__":
    unittest.main()
