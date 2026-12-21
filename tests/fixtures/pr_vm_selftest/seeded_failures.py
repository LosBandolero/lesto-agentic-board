"""Seeded failures for `bin/pr-vm selftest` (TKT-239). NOT part of the normal suite: this file is not named test*.py
and tests/fixtures is not a package, so unittest discovery never finds it. selftest copies it into a throwaway
commit as tests/test_zz_pr_vm_seeded.py and expects exactly these failures from the VM run:

    SQLite leg:      SeededLinuxOnly fails (Linux only: it passes on macOS), SeededPostgresOnly is skipped
    PostgreSQL leg:  both fail

If the VM run does not fail on them, the VM run cannot be trusted to catch a Linux-only or a PostgreSQL-only bug.
"""
import os
import sys
import unittest


class SeededLinuxOnly(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "fails on Linux only")
    def test_seeded_linux_only_failure(self):
        self.fail("seeded Linux-only failure (bin/pr-vm selftest)")


class SeededPostgresOnly(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("LESTO_TEST_DATABASE_URL", "").startswith("postgresql"),
                         "fails on PostgreSQL only")
    def test_seeded_postgres_only_failure(self):
        self.fail("seeded PostgreSQL-only failure (bin/pr-vm selftest)")
