"""The maintainer term: no leftover person-as-human in `src`.

Review low from #1783 (filed as #1786): `src/korapy/registry.py:4`
still named the registering person `a human`, and the same
pre-existing generic class survived in `src/korapy/doctor.py` (module
docstring, `MergeAutoSite`, `_check_merge_auto` docstring and detail)
and `src/korapy/backfill.py` (the `BLOCKED_LABELS` comment). The R6
rule (`ticketlint._HUMAN_RE`) already lints the old term out of
ticket bodies; this suite pins the source side: the six spots name
the maintainer, and no other `src` file names the person `human`
outside the intentional rule definition (`ticketlint.py`) and the
agent instructions (`prompts/`), which quote the old term to forbid
it. No subprocess, no network, no state dir.
"""

import unittest
from pathlib import Path

from korapy import backfill, doctor, registry
from korapy import ticketlint

SRC = Path(__file__).resolve().parent.parent / "src"

#: Files whose `human` mentions are intentional: the R6 rule
#: definition quoting the old term, and the agent prompts teaching
#: it. Everything else in `src` must not match `_HUMAN_RE`.
ALLOWLIST = {"korapy/ticketlint.py"}
ALLOWLIST_PREFIXES = ("korapy/prompts/",)


def unallowlisted_hits():
    """Every `_HUMAN_RE` hit in `src` outside the allowlist.

    Returns a sorted list of `path:line: text` strings. Pure over
    the checked-in tree; tests fail closed on an unreadable file.
    """
    found = []
    for path in sorted(SRC.rglob("*")):
        if not (path.suffix == ".py" or path.suffix == ".md"):
            continue
        rel = path.relative_to(SRC).as_posix()
        if rel in ALLOWLIST or rel.startswith(ALLOWLIST_PREFIXES):
            continue
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            for _ in ticketlint._HUMAN_RE.finditer(line):
                found.append(f"{rel}:{lineno}: {line.strip()}")
    return found


class RegistryTerms(unittest.TestCase):
    def test_registry_names_the_maintainer(self):
        self.assertIn("the maintainer", registry.__doc__ or "")
        self.assertIsNone(ticketlint._HUMAN_RE.search(registry.__doc__ or ""))


class DoctorTerms(unittest.TestCase):
    def test_module_docstring_names_the_maintainer(self):
        self.assertIn("the maintainer would run", doctor.__doc__ or "")
        self.assertIsNone(ticketlint._HUMAN_RE.search(doctor.__doc__ or ""))

    def test_merge_auto_site_names_the_maintainer(self):
        self.assertIn("without the maintainer", doctor.MergeAutoSite.__doc__ or "")
        self.assertIsNone(ticketlint._HUMAN_RE.search(doctor.MergeAutoSite.__doc__ or ""))

    def test_merge_auto_rows_name_the_maintainer(self):
        self.assertIn("without the maintainer", doctor._check_merge_auto.__doc__ or "")
        rows = doctor._check_merge_auto([doctor.MergeAutoSite("blue", True)])
        self.assertEqual(len(rows), 1)
        self.assertIn("without the maintainer", rows[0].detail)
        self.assertIsNone(ticketlint._HUMAN_RE.search(rows[0].detail))


class BackfillTerms(unittest.TestCase):
    def test_blocked_labels_comment_names_the_maintainer(self):
        text = (SRC / "korapy" / "backfill.py").read_text()
        self.assertIn("need the maintainer's eye", text)
        self.assertIsNone(ticketlint._HUMAN_RE.search(text))


class NoLeftoverHumanTerms(unittest.TestCase):
    def test_no_unallowlisted_human_terms_in_src(self):
        self.assertEqual(unallowlisted_hits(), [])
