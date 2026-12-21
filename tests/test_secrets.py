"""lesto/secrets.py (TKT-194, ADR-0013 §3 and §5): the permission-safe writer and the private-file rule.

- write_secret/write_file: a temp file in the same directory, the mode (and owner) in place before the first
  byte, fsync, os.replace, directory fsync; whatever the umask; on failure the old file is intact and no temp
  file is left; an unknown owner writes nothing
- private_file_problem: 0600 (or 0400) of the running user passes; any group/other bit, another owner, a
  directory fail with one line that names the path and the fix, never the content
"""
import os
import pwd
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import ROOT, assert_safe

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import secrets as secretfiles  # noqa: E402


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def leftovers(directory):
    return sorted(p.name for p in Path(directory).iterdir() if p.name.startswith("."))


class Writer(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-secrets-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)

    def test_write_secret_is_one_private_line(self):
        p = self.tmp / "db-password"
        self.assertEqual(secretfiles.write_secret(p, "hunter22"), p)
        self.assertEqual(p.read_text(), "hunter22\n", "exactly one trailing newline (dbconfig drops it)")
        self.assertEqual(mode_of(p), 0o600)
        self.assertTrue(stat.S_ISREG(os.stat(p).st_mode))
        self.assertEqual(leftovers(self.tmp), [], "no temp file left behind")
        secretfiles.write_secret(p, "second\n")
        self.assertEqual(p.read_text(), "second\n", "a newline the caller added is not doubled")
        self.assertEqual(mode_of(p), 0o600)

    def test_mode_and_owner_are_in_place_before_the_content_whatever_the_umask(self):
        seen = []
        real_write = os.write

        def recording_write(fd, data):
            st = os.fstat(fd)
            seen.append((stat.S_IMODE(st.st_mode), st.st_uid, st.st_size))
            return real_write(fd, data)

        os.umask(0o000)  # the widest umask: a plain open() would make 0666
        with mock.patch("os.write", recording_write):
            secretfiles.write_secret(self.tmp / "db-password", "hunter22", owner=os.geteuid())
        self.assertEqual(seen, [(0o600, os.geteuid(), 0)], "0600 and the owner were set on the empty file")
        self.assertEqual(mode_of(self.tmp / "db-password"), 0o600)

        os.umask(0o077)  # the service's umask (ADR-0013 §3): config.env must still come out 0644
        secretfiles.write_file(self.tmp / "config.env", "LESTO_PORT=7654\n", 0o644)
        self.assertEqual(mode_of(self.tmp / "config.env"), 0o644)
        self.assertEqual((self.tmp / "config.env").read_text(), "LESTO_PORT=7654\n")
        self.assertEqual(leftovers(self.tmp), [])

    def test_bytes_and_a_large_content(self):
        p = self.tmp / "blob"
        data = os.urandom(300_000)
        secretfiles.write_file(p, data, 0o600)
        self.assertEqual(p.read_bytes(), data)

    def test_replace_is_atomic_in_the_same_directory(self):
        p = self.tmp / "db-password"
        secretfiles.write_secret(p, "old")
        real_replace = os.replace
        swaps = []

        def checking_replace(src, dst):
            src, dst = Path(src), Path(dst)
            swaps.append((src.parent == p.parent, src.name.startswith("."), mode_of(src), src.read_text(), dst))
            return real_replace(src, dst)

        with mock.patch("os.replace", checking_replace):
            secretfiles.write_secret(p, "new")
        self.assertEqual(swaps, [(True, True, 0o600, "new\n", p)],
                         "the complete 0600 temp file in the same directory is renamed over the old one")
        self.assertEqual(p.read_text(), "new\n")

    def test_a_failed_write_keeps_the_old_file_and_leaves_no_temp_file(self):
        p = self.tmp / "db-password"
        secretfiles.write_secret(p, "old")
        for broken in ("os.fsync", "os.write"):
            with self.subTest(broken), mock.patch(broken, side_effect=OSError(28, "No space left on device")):
                with self.assertRaises(OSError):
                    secretfiles.write_secret(p, "new")
            self.assertEqual(p.read_text(), "old\n", "the previous file is intact")
            self.assertEqual(mode_of(p), 0o600)
            self.assertEqual(leftovers(self.tmp), [], "the temp file was removed")
        with self.assertRaises(OSError):
            secretfiles.write_secret(self.tmp / "no-such-dir" / "db-password", "x")

    def test_owner_and_group(self):
        me, my_group = os.geteuid(), os.getegid()
        name = pwd.getpwuid(me).pw_name
        self.assertEqual(secretfiles.resolve_owner(None, None), (-1, -1))
        self.assertEqual(secretfiles.resolve_owner("12", 34), (12, 34))
        self.assertEqual(secretfiles.resolve_owner(name, my_group), (me, my_group))
        p = self.tmp / "db-password"
        secretfiles.write_secret(p, "s", owner=name, group=my_group)
        self.assertEqual((os.stat(p).st_uid, os.stat(p).st_gid, mode_of(p)), (me, my_group, 0o600))

        other = self.tmp / "other"
        with self.assertRaises(LookupError) as cm:
            secretfiles.write_secret(other, "s", owner="no-such-user-lesto-tkt194")
        self.assertIn("no-such-user-lesto-tkt194", str(cm.exception))
        with self.assertRaises(LookupError):
            secretfiles.write_secret(other, "s", group="no-such-group-lesto-tkt194")
        self.assertFalse(other.exists(), "an unknown account writes nothing")
        self.assertEqual(leftovers(self.tmp), [])
        if me != 0:  # only root may give a file away: a non-root writer gets the OS's refusal, cleanly
            with self.assertRaises(PermissionError):
                secretfiles.write_secret(other, "s", owner=0)
            self.assertFalse(other.exists())
            self.assertEqual(leftovers(self.tmp), [])

    def test_names_for_messages(self):
        me = os.geteuid()
        self.assertEqual(secretfiles.account_name(me), pwd.getpwuid(me).pw_name)
        self.assertEqual(secretfiles.describe_uid(me), f"{pwd.getpwuid(me).pw_name} (uid {me})")
        unused = 65_432
        while unused < 70_000:
            try:
                pwd.getpwuid(unused)
                unused += 1
            except KeyError:
                break
        self.assertEqual((secretfiles.account_name(unused), secretfiles.describe_uid(unused)),
                         (str(unused), f"uid {unused}"))


class PrivateFileRule(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-secrets-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.f = self.tmp / "db-password"
        self.f.write_text("hunter22\n")

    def test_a_private_file_of_the_running_user_passes(self):
        for mode in (0o600, 0o400):
            self.f.chmod(mode)
            self.assertIsNone(secretfiles.private_file_problem(self.f), oct(mode))
        link = self.tmp / "link"
        link.symlink_to(self.f)
        self.assertIsNone(secretfiles.private_file_problem(link), "a symlink is judged by its target")
        self.assertIsNone(secretfiles.private_file_problem(self.tmp / "missing"),
                          "a file that can't be stat'ed is the reader's error, not this one")

    def test_group_or_world_bits_fail(self):
        for mode in (0o644, 0o640, 0o604, 0o660, 0o620, 0o602, 0o666, 0o440, 0o601, 0o610):
            with self.subTest(oct(mode)):
                self.f.chmod(mode)
                problem = secretfiles.private_file_problem(self.f)
                self.assertIn("readable by group or others", problem)
                self.assertIn(f"mode {mode:03o}", problem)
                self.assertIn(f"chmod 600 {self.f}", problem)
                self.assertNotIn("hunter22", problem)

    def test_another_owner_fails(self):
        self.f.chmod(0o600)
        me = os.geteuid()
        problem = secretfiles.private_file_problem(self.f, uid=me + 1)
        self.assertIn(f"owned by {secretfiles.describe_uid(me)}", problem)
        self.assertIn("not by the user running Lesto", problem)
        self.assertIn(f"chown {secretfiles.account_name(me + 1)} {self.f}", problem)
        self.assertNotIn("hunter22", problem)
        with mock.patch("os.geteuid", return_value=me + 1):
            self.assertEqual(secretfiles.private_file_problem(self.f), problem, "the default is the running user")

    def test_not_a_regular_file_fails(self):
        d = self.tmp / "dir"
        d.mkdir(mode=0o700)
        self.assertIn("not a regular file", secretfiles.private_file_problem(d))


if __name__ == "__main__":
    unittest.main()
