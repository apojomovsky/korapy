"""The suite temp root: tmpfs where available, else the default."""

import unittest

from tests import (
    MIN_TMPFS_FREE_BYTES,
    _fstype,
    _parse_mounts,
    _tmpfs_candidates,
    choose_tmp_base,
)

GIB = 1 << 30

MOUNTS = """\
tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0
/dev/sda1 / ext4 rw 0 0
tmpfs /run/user/1000 tmpfs rw,nosuid,nodev,mode=700 0 0
"""


class ParseMounts(unittest.TestCase):
    def test_maps_mount_points_to_fstypes(self):
        mounts = _parse_mounts(MOUNTS)
        self.assertEqual(mounts["/dev/shm"], "tmpfs")
        self.assertEqual(mounts["/"], "ext4")
        self.assertEqual(mounts["/run/user/1000"], "tmpfs")

    def test_short_and_blank_lines_are_ignored(self):
        self.assertEqual(_parse_mounts("garbage\n\n"), {})

    def test_empty_text_is_no_mounts(self):
        self.assertEqual(_parse_mounts(""), {})


class Fstype(unittest.TestCase):
    def test_exact_mount_point(self):
        self.assertEqual(_fstype("/dev/shm", _parse_mounts(MOUNTS)), "tmpfs")

    def test_deepest_mount_wins(self):
        self.assertEqual(_fstype("/run/user/1000/x", _parse_mounts(MOUNTS)), "tmpfs")
        self.assertEqual(_fstype("/tmp/x", _parse_mounts(MOUNTS)), "ext4")

    def test_unknown_with_no_root_is_empty(self):
        self.assertEqual(_fstype("/nowhere", {}), "")


class Candidates(unittest.TestCase):
    def test_shared_memory_first_then_runtime_dir(self):
        env = {"XDG_RUNTIME_DIR": "/run/user/1000"}
        self.assertEqual(_tmpfs_candidates(env), ["/dev/shm", "/run/user/1000"])

    def test_missing_runtime_dir_is_just_shared_memory(self):
        self.assertEqual(_tmpfs_candidates({}), ["/dev/shm"])


class ChooseTmpBase(unittest.TestCase):
    def test_first_roomy_tmpfs_wins(self):
        entries = [("/dev/shm", "tmpfs", 7 * GIB), ("/run/user/1000", "tmpfs", 7 * GIB)]
        self.assertEqual(choose_tmp_base(entries), "/dev/shm")

    def test_full_tmpfs_falls_to_the_next(self):
        entries = [("/dev/shm", "tmpfs", 10), ("/run/user/1000", "tmpfs", 2 * GIB)]
        self.assertEqual(choose_tmp_base(entries), "/run/user/1000")

    def test_non_tmpfs_never_wins(self):
        self.assertIsNone(choose_tmp_base([("/tmp", "ext4", 100 * GIB)]))

    def test_unmeasurable_space_never_wins(self):
        self.assertIsNone(choose_tmp_base([("/dev/shm", "tmpfs", None)]))

    def test_no_candidates_is_no_base(self):
        self.assertIsNone(choose_tmp_base([]))

    def test_threshold_is_one_gibibyte(self):
        self.assertEqual(MIN_TMPFS_FREE_BYTES, GIB)
        self.assertIsNone(choose_tmp_base([("/dev/shm", "tmpfs", GIB - 1)]))
        self.assertEqual(choose_tmp_base([("/dev/shm", "tmpfs", GIB)]), "/dev/shm")


if __name__ == "__main__":
    unittest.main()
