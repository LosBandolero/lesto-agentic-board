"""SECURITY.md (TKT-299): the public-address claim and what was checked cannot drift away silently.

The claim paragraph and the "What has been checked" section were approved by the owner as written (2026-12-29).
These tests pin their key sentences and the list of what was not run, and that the sentences of the other documents
about what ran stay in step with them. Pure text checks: they run nothing.
"""
import re
import unittest

import doc_links
from harness import ROOT

SECURITY = ROOT / "SECURITY.md"


def flat(text):
    return re.sub(r"\s+", " ", text)


class SecurityClaim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = SECURITY.read_text(encoding="utf-8")
        cls.text = flat(cls.raw)

    def section(self, title, next_title):
        start = self.text.index(title)
        return self.text[start:self.text.index(next_title, start)]

    def test_the_claim_paragraph_is_as_approved(self):
        claim = self.section("**Lesto is for a small team", "### What has been checked")
        for want in (
                "Lesto is for a small team that trusts each other, on one machine.",
                "It is supported on a public address for a small team when it runs as a service install "
                "(the release zip, or pip in a virtual environment made by root), with accounts, behind a TLS proxy, "
                "with `LESTO_PUBLIC_URL` set to its https address.",
                "It is also fine over loopback or a private network such as Tailscale.",
                "It has had no independent security audit and has no multi-factor sign-in yet.**",
                "Do not expose a checkout, `lesto serve` or a pipx install to the internet: those are for one "
                "person on one machine."):
            with self.subTest(want=want):
                self.assertIn(want, claim)

    def test_the_blanket_prohibition_is_gone(self):
        self.assertNotIn("Do not expose it to the open internet", self.text)
        self.assertNotIn("No rate limiting of the API", self.text)

    def test_what_was_checked_and_what_was_not(self):
        checked = self.section("### What has been checked", "### What protects an instance")
        for want in ("Debian 12 and Ubuntu 24.04", "(arm64)", "local virtual machines",
                     "nginx and Caddy", "It has not been run on x86_64",
                     "SELinux enforcing (RHEL, Rocky, Alma, Fedora)", "behind a real domain",
                     "or exposed to the internet", "Treat those as untried",
                     "nobody outside the project has audited it",
                     "the macOS service install", "Tailscale (Serve and Funnel)",
                     "Caddy or nginx on a real domain", "releases after 0.6.11"):
            with self.subTest(want=want):
                self.assertIn(want, checked)
        # nothing about the service install being run on a real server
        self.assertNotRegex(checked, r"(?i)tested on a real server|verified on a real server")

    def test_the_proxy_limit_names_both_proxies(self):
        for want in ("`proxy_http_version 1.1`", "Caddy with `Host` rewritten and forwarding headers removed",
                     "cannot be told from a local program"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)

    def test_a_missing_settings_file_requires_accounts(self):
        self.assertIn("A service whose settings file is missing requires accounts.", self.text)
        self.assertIn("An upgrade does not close an existing service install", self.text)

    def test_known_limits_are_listed(self):
        for want in ("An `admin` token or session is full control by design",
                     "Sessions are not capped per user",
                     "Lesto does not rate limit health, the page or the web app's static files (API metadata and the OpenAPI document count against the per-address limit, and against the caller's read limit when signed in)",
                     "Version and build are shown without a login",
                     "pip` and `pipx` installs take dependencies within the ranges",
                     "People who share an address share its block",
                     "the slowed and blocked sign-ins above"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)

    def test_its_links_resolve(self):
        for target in doc_links.relative_targets(self.raw):
            path = target.partition("#")[0]
            with self.subTest(link=target):
                self.assertTrue((ROOT / path).exists(), target)


class OtherDocsAgree(unittest.TestCase):
    """What the other documents say ran must not contradict SECURITY.md or the VM results."""

    def test_no_stale_not_yet_run_sentence_for_what_ran(self):
        changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
        unreleased = changelog.split("## [0.6.11]")[0]
        for stale in ("Not yet run on Linux", "not yet run on a real server** (TKT-298)",
                      "Not run on a real Linux machine yet", "Written from the code; not yet run",
                      "is written and not yet\n  run"):
            with self.subTest(stale=stale):
                self.assertNotIn(stale, unreleased)
        # still true, and kept: the repair of a half-switched machine has not been run
        self.assertIn("has **not been run**", unreleased)

    def test_the_guide_and_operating_do_not_call_the_ran_parts_untested(self):
        guide = (ROOT / "docs" / "deploy-public-server.md").read_text(encoding="utf-8")
        operating = (ROOT / "docs" / "operating.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("Not run on Linux yet", operating)
        self.assertNotIn("written from the code, not yet run", flat(operating))
        self.assertNotIn("written from the code, not yet run", flat(readme))
        self.assertNotIn("has not been run on Linux yet", guide)
        self.assertNotIn("Never expose Lesto to the open internet", readme + operating)
        # what still was not run stays said
        not_verified = guide.split("**Not verified:**")[1]
        for want in ("per-token burst", "x86_64", "SELinux", "A real domain"):
            with self.subTest(want=want):
                self.assertIn(want, not_verified)


if __name__ == "__main__":
    unittest.main()
