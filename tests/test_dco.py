"""bin/dco-check (TKT-144, TKT-149): the DCO stage's script, on throwaway git repos in temp dirs.

A commit passes only with a Signed-off-by matching its author; merges aren't checked; the default range is the
branch's commits not on main; --warn-only-author turns that author's failures into warnings (the maintainer,
until the public launch). Nothing here touches the checkout's own git repo.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from harness import ROOT, assert_safe

SCRIPT = ROOT / "bin" / "dco-check"
JANE = ("Jane Doe", "jane@example.com")
MAINT = ("Mai Ntainer", "maint@example.com")


@unittest.skipUnless(shutil.which("git"), "git is not installed")
class DcoCheck(unittest.TestCase):
    def setUp(self):
        self.dir = assert_safe(tempfile.mkdtemp(prefix="lesto-dco-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.dir),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "LC_ALL": "C"}
        self.git("init", "-q", "-b", "main")
        self.commit("root", MAINT, signoff=MAINT)

    def git(self, *args, author=MAINT):
        env = dict(self.env, GIT_AUTHOR_NAME=author[0], GIT_AUTHOR_EMAIL=author[1],
                   GIT_COMMITTER_NAME=author[0], GIT_COMMITTER_EMAIL=author[1])
        return subprocess.run(["git", *args], cwd=self.dir, env=env, check=True, capture_output=True,
                              text=True).stdout

    def commit(self, msg, author, signoff=None):
        body = msg + (f"\n\nSigned-off-by: {signoff[0]} <{signoff[1]}>" if signoff else "")
        self.git("commit", "-q", "--allow-empty", "-m", body, author=author)

    def check(self, *args):
        r = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=self.dir, env=self.env,
                           capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout + r.stderr

    def branch(self):
        self.git("checkout", "-q", "-b", "feature")

    def test_signed_branch_passes(self):
        self.branch()
        self.commit("one", JANE, signoff=JANE)
        self.commit("two", JANE, signoff=("  jane   DOE ", "JANE@example.com"))  # case and spaces don't matter
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("main..HEAD: 2 commit(s) checked, 2 signed off, 0 bot(s), 0 warning(s), 0 failure(s)", out)

    def test_unsigned_or_mismatched_commit_fails_with_the_fix(self):
        self.branch()
        self.commit("signed", JANE, signoff=JANE)
        self.commit("unsigned", JANE)
        self.commit("someone else signed", JANE, signoff=("Jane Doe", "other@example.com"))
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("DCO FAILED"), 2, out)
        self.assertIn("author Jane Doe <jane@example.com>: no matching Signed-off-by", out)
        self.assertIn("has: jane doe <other@example.com>", out)
        self.assertIn("git commit --amend -s --no-edit", out)
        self.assertIn("git rebase --signoff main", out)
        self.assertIn("--force-with-lease", out)
        self.assertIn("git config user.email", out, "says the sign-off comes from the git config")
        self.assertNotIn("already on main", out)

    def test_the_fix_it_prints_works(self):
        """Following the printed commands on the branch makes the check pass."""
        self.branch()
        self.commit("unsigned one", JANE)
        self.commit("unsigned two", JANE)
        self.assertEqual(self.check()[0], 1)
        self.git("rebase", "-q", "--signoff", "main", author=JANE)
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("2 signed off", out)

    def test_on_main_says_main_is_not_rewritten(self):
        self.commit("unsigned on main", JANE)
        code, out = self.check("--on-main", "HEAD~1..HEAD")
        self.assertEqual(code, 1, out)
        self.assertIn("already on main, which is never rewritten", out)
        self.assertIn("git commit -s", out)
        self.assertNotIn("--force-with-lease", out)

    def test_signoff_must_be_in_the_trailer_block(self):
        """A Signed-off-by quoted in the body, followed by another paragraph, is not a sign-off."""
        self.branch()
        self.commit(f"quoted\n\nSigned-off-by: {JANE[0]} <{JANE[1]}>\n\nmore text after it", JANE)
        self.assertEqual(self.check()[0], 1)
        self.commit("with other trailers", JANE,
                    signoff=JANE)  # Signed-off-by next to Co-Authored-By etc. still counts
        self.git("commit", "-q", "--allow-empty", "-m",
                 f"t\n\nCo-Authored-By: X <x@example.com>\nSigned-off-by: {JANE[0]} <{JANE[1]}>", author=JANE)
        code, out = self.check("HEAD~2..HEAD")
        self.assertEqual(code, 0, out)

    def test_github_app_bots_are_skipped(self):
        self.branch()
        self.commit("Bump x", ("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com"))
        self.commit("Bump y", ("renovate[bot]", "renovate[bot]@users.noreply.github.com"))
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("2 commit(s) checked, 0 signed off, 2 bot(s), 0 warning(s), 0 failure(s)", out)
        self.assertEqual(out.count("is a GitHub App bot"), 2, out)

    def test_lookalike_bots_are_checked(self):
        self.branch()
        self.commit("bot name, own address", ("dependabot[bot]", "me@example.com"))
        self.commit("bot address, own name", ("Jane Doe", "49699333+dependabot[bot]@users.noreply.github.com"))
        self.commit("someone else's bot address", ("evil[bot]", "1+dependabot[bot]@users.noreply.github.com"))
        self.commit("person's noreply address", ("jane", "1+jane@users.noreply.github.com"))
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertEqual(out.count("DCO FAILED"), 4, out)
        self.assertIn("0 bot(s)", out)

    def test_main_commits_are_not_in_the_default_range(self):
        self.commit("unsigned on main", JANE)
        self.branch()
        self.commit("signed", JANE, signoff=JANE)
        self.assertEqual(self.check()[0], 0)
        code, out = self.check("HEAD~2..HEAD")  # an explicit range does include it
        self.assertEqual(code, 1, out)

    def test_origin_main_is_preferred(self):
        self.commit("unsigned, but on origin/main", JANE)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("reset", "-q", "--hard", "HEAD~1")   # local main is behind origin/main
        self.git("checkout", "-q", "-b", "feature", "origin/main")
        self.assertEqual(self.check("main..HEAD")[0], 1)  # against the stale local main it would fail
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("origin/main..HEAD: 0 commit(s)", out)

    def test_merges_are_skipped(self):
        self.branch()
        self.commit("signed", JANE, signoff=JANE)
        self.git("checkout", "-q", "main")
        self.commit("signed on main", MAINT, signoff=MAINT)
        self.git("merge", "-q", "--no-ff", "-m", "Merge feature (unsigned)", "feature")
        code, out = self.check("HEAD~1..HEAD")
        self.assertEqual(code, 0, out)
        self.assertIn("1 commit(s) checked", out)

    def test_warn_only_author(self):
        self.branch()
        self.commit("maintainer, unsigned", MAINT)
        self.commit("contributor, unsigned", JANE)
        code, out = self.check("--warn-only-author", "MAINT@example.com")
        self.assertEqual(code, 1, out)
        self.assertIn("DCO warning", out)
        self.assertIn("1 warning(s), 1 failure(s)", out)
        self.git("reset", "-q", "--hard", "HEAD~1")
        code, out = self.check("--warn-only-author", "maint@example.com")
        self.assertEqual(code, 0, out)

    def test_bad_range_and_usage(self):
        self.assertEqual(self.check("nope..HEAD")[0], 2)
        self.assertEqual(self.check("--warn-only-author")[0], 2)
        self.assertEqual(self.check("--bogus")[0], 2)
        self.git("checkout", "-q", "-b", "other")
        self.git("branch", "-q", "-D", "main")
        code, out = self.check()
        self.assertEqual(code, 2)
        self.assertIn("neither origin/main nor main", out)

    def test_script_is_executable_and_stdlib_only(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))
        self.assertTrue(SCRIPT.read_text().startswith("#!/usr/bin/env python3\n"))
        imports = {ln.split()[1] for ln in SCRIPT.read_text().splitlines() if ln.startswith("import ")}
        self.assertLessEqual(imports, {"re", "subprocess", "sys"})


if __name__ == "__main__":
    unittest.main()
