import io
import os
import subprocess
import unittest
import unittest.mock
from contextlib import redirect_stdout

from korapy import checkstamp, gitrun, push
from tests import support


def _proc(rc=0, out="", err=""):
    return subprocess.CompletedProcess(["git"], rc, out, err)


class FakeGit:
    """A git remote plus the pre-push hook, with no network.

    Each `push` first runs the hook logic from `.githooks/pre-push`:
    a fresh proof for the tree skips the suite, otherwise the suite
    runs (counted) and stamps the pinned proof. Then the scripted
    transport result applies: success lands HEAD on the remote unless
    `pin_remote` holds it back.
    """

    NOW = 1_800_000_000

    def __init__(self, head="HEAD1", tree="TREE1", remote="OLD", branch="fix/x"):
        self.envs = []
        self.head = head
        self.tree = tree
        self.remote = remote
        self.branch = branch
        self.dirty = False
        self.stamp = ""
        self.suite_runs = 0
        self.pushes = 0
        self.pin_remote = False
        self.push_script = []
        self.ls_error = None
        self.detached = False

    def _args(self, argv):
        assert argv[0] == "git"
        if argv[1] == "-C":
            return argv[3:]
        return argv[1:]

    def run(self, argv, timeout=300, env=None):
        self.envs.append(env)
        args = self._args(argv)
        if args == ["rev-parse", "HEAD"]:
            return _proc(0, self.head + "\n")
        if args == ["rev-parse", "HEAD^{tree}"]:
            return _proc(0, self.tree + "\n")
        if args == ["branch", "--show-current"]:
            return _proc(0, "" if self.detached else self.branch + "\n")
        if args == ["status", "--porcelain"]:
            return _proc(0, " M f\n" if self.dirty else "")
        if args[:1] == ["ls-remote"]:
            if self.ls_error is not None:
                return _proc(*self.ls_error)
            ref = args[2]
            body = f"{self.remote}\t{ref}\n" if self.remote else ""
            return _proc(0, body)
        if args[:1] == ["push"]:
            self.pushes += 1
            if not checkstamp.stamp_covers(
                self.stamp, self.tree, checkstamp.LOCAL_PYTHONS, self.NOW
            ):
                self.suite_runs += 1
                self.stamp = checkstamp.format_stamp(self.tree, checkstamp.LOCAL_PYTHONS, self.NOW)
            if self.push_script:
                rc, err = self.push_script.pop(0)
                if rc == 0 and not self.pin_remote:
                    self.remote = self.head
                return _proc(rc, "", err)
            if not self.pin_remote:
                self.remote = self.head
            return _proc(0, "")
        raise AssertionError(f"unexpected git call: {args}")

    def read(self, path):
        if not self.stamp:
            raise OSError("no stamp")
        return self.stamp

    def write(self, path, text):
        self.stamp = text


def _push(git, **kwargs):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = push.verified_push(
            "/fake", run=git.run, out=lambda msg: print(msg, file=buf), **kwargs
        )
    return code, buf.getvalue()


class VerifiedPushTest(unittest.TestCase):
    def test_an_undecodable_branch_name_is_refused_not_pushed(self):
        git = FakeGit(branch="fix/caf\ufffd")
        code, out = _push(git)
        self.assertEqual((code, git.pushes), (4, 0))
        self.assertIn("not valid UTF-8", out)

    def test_first_push_verifies(self):
        git = FakeGit()
        code, out = _push(git)
        self.assertEqual(code, 0)
        self.assertEqual(git.pushes, 1)
        self.assertIn("verified", out)

    def test_retry_after_dropped_push_skips_suite(self):
        git = FakeGit()
        git.push_script = [(128, "error: failed to push some refs"), (0, "")]
        code, out = _push(git)
        self.assertEqual(code, 0)
        self.assertEqual(git.pushes, 2)
        self.assertEqual(git.suite_runs, 1)
        self.assertIn("retrying once", out)

    def test_mismatch_after_retry_exits_nonzero(self):
        git = FakeGit()
        git.pin_remote = True
        code, _ = _push(git)
        self.assertEqual(code, 1)
        self.assertEqual(git.pushes, 2)

    def test_hook_refusal_does_not_retry(self):
        git = FakeGit()
        git.push_script = [(1, "pre-push: test suite failed\n")]
        code, _ = _push(git)
        self.assertEqual(code, 1)
        self.assertEqual(git.pushes, 1)
        self.assertEqual(git.suite_runs, 1)

    def test_unreachable_push_exits_three(self):
        git = FakeGit()
        git.push_script = [(128, "ssh: connect to host github.com: Connection timed out")]
        code, _ = _push(git)
        self.assertEqual(code, 3)
        self.assertEqual(git.pushes, 1)

    def test_unverifiable_remote_exits_three(self):
        git = FakeGit()
        git.ls_error = (128, "", "Could not resolve hostname github.com")
        code, _ = _push(git)
        self.assertEqual(code, 3)

    def test_detached_head_exits_config(self):
        git = FakeGit()
        git.detached = True
        code, _ = _push(git)
        self.assertEqual(code, 4)
        self.assertEqual(git.pushes, 0)


class ProofDecisionTest(unittest.TestCase):
    """The hook's one skip resolver: the shared proof in, one decision out.

    A dirty tree, a missing, corrupt, stale, foreign-tree or
    subset-interpreter proof all run the suite. Only a fresh proof
    covering the pinned set for the identical clean tree skips it: a
    matrix proof covers as a superset.
    """

    TREE = "9" * 40
    OTHER = "8" * 40
    NOW = 1_800_000_000

    def decide(self, matrix="fresh", dirty=False):
        matrices = {
            "fresh": checkstamp.format_stamp(self.TREE, checkstamp.LOCAL_PYTHONS, self.NOW),
            "matrix": checkstamp.format_stamp(self.TREE, checkstamp.MATRIX_PYTHONS, self.NOW),
            "missing": "",
            "corrupt": "not-a-stamp\n",
            "stale": checkstamp.format_stamp(
                self.TREE,
                checkstamp.LOCAL_PYTHONS,
                self.NOW - checkstamp.STAMP_MAX_AGE_S - 1,
            ),
            "different-tree": checkstamp.format_stamp(
                self.OTHER, checkstamp.LOCAL_PYTHONS, self.NOW
            ),
            "different-pythons": checkstamp.format_stamp(self.TREE, ("3.11",), self.NOW),
        }
        return push.proof_decision(matrices[matrix], tree=self.TREE, now=self.NOW, dirty=dirty)

    def test_a_pinned_proof_skips_the_suite(self):
        self.assertEqual(self.decide(matrix="fresh"), (True, "proof"))

    def test_a_matrix_proof_covers_the_pinned_need(self):
        self.assertEqual(self.decide(matrix="matrix"), (True, "proof"))

    def test_no_proof_runs_the_suite(self):
        self.assertEqual(self.decide(matrix="missing"), (False, "missing"))

    def test_a_stale_proof_runs_the_suite(self):
        self.assertEqual(self.decide(matrix="stale"), (False, "stale"))

    def test_a_proof_for_another_tree_runs_the_suite(self):
        self.assertEqual(self.decide(matrix="different-tree"), (False, "different-tree"))

    def test_a_dirty_tree_runs_the_suite_despite_a_fresh_proof(self):
        self.assertEqual(self.decide(matrix="fresh", dirty=True), (False, "dirty-tree"))

    def test_a_corrupt_proof_runs_the_suite(self):
        self.assertEqual(self.decide(matrix="corrupt"), (False, "corrupt"))

    def test_a_subset_proof_runs_the_suite(self):
        self.assertEqual(
            self.decide(matrix="different-pythons"),
            (False, "different-pythons"),
        )


class HookDecisionTest(unittest.TestCase):
    """hook_decision gathers the hook's real inputs through injectable seams."""

    TREE = "9" * 40
    NOW = 1_800_000_000

    def setUp(self):
        self.dirty = False
        self.matrix_text = ""

    def git(self, argv, timeout=300, env=None):
        args = argv[3:] if argv[1] == "-C" else argv[1:]
        if args == ["rev-parse", "HEAD^{tree}"]:
            return _proc(0, self.TREE + "\n")
        if args == ["status", "--porcelain"]:
            return _proc(0, " M f\n" if self.dirty else "")
        raise AssertionError(f"unexpected git call: {args}")

    def matrix_read(self, path):
        if not self.matrix_text:
            raise OSError("no stamp")
        return self.matrix_text

    def decide(self):
        return push.hook_decision(
            "/fake",
            run=self.git,
            matrix_read=self.matrix_read,
            env={},
            now=self.NOW,
        )

    def fresh_proof(self):
        return checkstamp.format_stamp(self.TREE, checkstamp.LOCAL_PYTHONS, self.NOW)

    def test_a_fresh_proof_skips_the_suite(self):
        self.matrix_text = self.fresh_proof()
        self.assertEqual(self.decide(), (True, "proof"))

    def test_a_matrix_proof_skips_the_suite(self):
        self.matrix_text = checkstamp.format_stamp(self.TREE, checkstamp.MATRIX_PYTHONS, self.NOW)
        self.assertEqual(self.decide(), (True, "proof"))

    def test_a_dirty_tree_runs_the_suite(self):
        self.matrix_text = self.fresh_proof()
        self.dirty = True
        self.assertEqual(self.decide(), (False, "dirty-tree"))

    def test_no_proof_runs_the_suite(self):
        self.assertEqual(self.decide(), (False, "missing"))


class PushEnvTest(unittest.TestCase):
    ENV = {
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_TERMINAL_PROMPT": "0",
    }

    def test_the_push_env_reaches_every_git_call(self):
        git = FakeGit()
        code, _ = _push(git, env=self.ENV)
        self.assertEqual(code, 0)
        self.assertTrue(git.envs)
        for seen in git.envs:
            self.assertEqual(support.env_diff(seen, self.ENV), [])

    def test_no_env_means_no_extra_env_on_any_call(self):
        git = FakeGit()
        code, _ = _push(git)
        self.assertEqual(code, 0)
        self.assertTrue(git.envs)
        for seen in git.envs:
            self.assertTrue(seen is None, "the call sets an environment")

    def test_default_run_merges_the_env_over_the_process_env(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return push.subprocess.CompletedProcess(argv, 0, b"", b"")

        with unittest.mock.patch.object(push.subprocess, "run", fake_run):
            push.default_run(["git", "status"], env={"GIT_TERMINAL_PROMPT": "0"})
        self.assertEqual(seen["env"]["GIT_TERMINAL_PROMPT"], "0")
        # Names only: a failure must not print the environment.
        self.assertIn("PATH", sorted(seen["env"]))

    def test_default_run_without_env_inherits_the_process_env(self):
        seen = {}

        def fake_run(argv, **kwargs):
            seen.update(kwargs)
            return push.subprocess.CompletedProcess(argv, 0, b"", b"")

        with unittest.mock.patch.object(push.subprocess, "run", fake_run):
            push.default_run(["git", "status"])
        want = {**os.environ, **gitrun.NO_GRAFTS}
        # Names only: a failure must not print the environment.
        self.assertEqual(support.env_diff(seen["env"], want), [])


class StampTest(unittest.TestCase):
    """The pinned proof round-trips through record_pass into hook_decision."""

    NOW = 1_800_000_000

    def decide(self, git):
        return push.hook_decision("/fake", run=git.run, matrix_read=git.read, env={}, now=self.NOW)

    def test_stamp_hit_skips_suite(self):
        git = FakeGit()
        self.assertEqual(self.decide(git), (False, "missing"))
        self.assertTrue(push.record_pass("/fake", run=git.run, write=git.write, now=self.NOW))
        self.assertEqual(self.decide(git), (True, "proof"))

    def test_tree_change_invalidates_stamp(self):
        git = FakeGit()
        push.record_pass("/fake", run=git.run, write=git.write, now=self.NOW)
        git.tree = "TREE2"
        self.assertEqual(self.decide(git), (False, "different-tree"))

    def test_an_unresolvable_tree_never_stamps(self):
        git = FakeGit()
        git.tree = ""
        self.assertFalse(push.record_pass("/fake", run=git.run, write=git.write, now=self.NOW))
        self.assertEqual(self.decide(git), (False, "missing"))

    def test_a_failed_write_reads_as_a_miss(self):
        git = FakeGit()

        def failing(path, text):
            raise OSError("read-only cache")

        self.assertFalse(push.record_pass("/fake", run=git.run, write=failing, now=self.NOW))
        self.assertEqual(self.decide(git), (False, "missing"))


class WorkingDirtyTest(unittest.TestCase):
    """An unreadable status reads as dirty: the gate fails closed."""

    def test_an_unreadable_status_reads_as_dirty(self):
        def run(argv, timeout=300, env=None):
            return _proc(1, "", "fatal: cannot lock ref")

        self.assertTrue(push.working_dirty("/fake", run=run))


if __name__ == "__main__":
    unittest.main()


class DefaultRunTimeoutTest(unittest.TestCase):
    """`git push` runs the full suite in its hook; it must outlive 300 s."""

    def _timeout_for(self, argv):
        seen = {}

        def fake_run(args, **kwargs):
            seen.update(kwargs)
            return push.subprocess.CompletedProcess(args, 0, b"", b"")

        with unittest.mock.patch.object(push.subprocess, "run", fake_run):
            push.default_run(argv)
        return seen["timeout"]

    def test_push_gets_the_long_timeout(self):
        self.assertEqual(
            self._timeout_for(["git", "-C", "/w", "push", "origin", "b"]), push.PUSH_TIMEOUT_S
        )

    def test_other_git_calls_keep_the_short_timeout(self):
        self.assertEqual(
            self._timeout_for(["git", "-C", "/w", "ls-remote", "origin"]), push.GIT_TIMEOUT_S
        )


class RecordPassTest(unittest.TestCase):
    """record_pass stamps the pinned proof where the gates read it."""

    NOW = 1_800_000_000
    TREE = "9" * 40

    def test_a_pass_stamps_the_shared_stamp_file(self):
        from korapy import checkstamp

        calls = []

        def write(path, text):
            calls.append((path, text))

        env = {"KORAPY_STATE": "/tmp/x", "KORAPY_CACHE": "/tmp/c"}
        self.assertTrue(push.record_pass(tree=self.TREE, env=env, write=write, now=self.NOW))
        ((path, text),) = calls
        self.assertEqual(path, checkstamp.stamp_path(self.TREE, env))
        self.assertTrue(
            checkstamp.stamp_covers(text, self.TREE, checkstamp.LOCAL_PYTHONS, self.NOW)
        )

    def test_a_bare_record_pass_resolves_the_working_directory(self):
        seen = {}

        def run(argv, timeout=300, env=None):
            seen["argv"] = argv
            return _proc(0, self.TREE + "\n")

        with unittest.mock.patch.object(push.os, "getcwd", return_value="/work"):
            self.assertTrue(push.record_pass(run=run, write=lambda path, text: None, now=self.NOW))
        self.assertEqual(seen["argv"][:3], ["git", "-C", "/work"])
