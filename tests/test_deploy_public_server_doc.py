"""docs/deploy-public-server.md (TKT-297): the server deploy guide stays linked, public and honest about its status.

Its relative links and anchors resolve, README and operating.md link it, the public export keeps it, and while no
real-server test has passed (TKT-298) it must not claim to be verified.
"""
import re
import unittest

import doc_links
from harness import ROOT

from lesto import ratelimit

DOC = ROOT / "docs" / "deploy-public-server.md"
MANIFEST = ROOT / "bin" / "export-public.manifest"
# bin/export-public leaves its own manifest out of the public tree, so there is nothing to read there (TKT-344)
IS_PRIVATE_TREE = MANIFEST.exists()


class DeployGuide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text()

    def test_relative_links_resolve(self):
        for target in doc_links.relative_targets(self.text):
            path = target.partition("#")[0]
            with self.subTest(link=target):
                self.assertTrue((DOC.parent / path).resolve().exists(), target)

    def test_anchors_resolve(self):
        mine = doc_links.anchors(self.text)
        for target in doc_links.relative_targets(self.text) + re.findall(r"\]\((#[^)]+)\)", self.text):
            path, _, anchor = target.partition("#")
            if not anchor:
                continue
            with self.subTest(link=target):
                known = mine if not path else doc_links.anchors((DOC.parent / path).read_text())
                self.assertIn(anchor, known)

    def test_linked_from_readme_and_operating(self):
        readme = (ROOT / "README.md").read_text()
        self.assertIn(doc_links.BLOB + "docs/deploy-public-server.md", readme)
        self.assertIn("deploy-public-server.md", (ROOT / "docs" / "operating.md").read_text())

    @unittest.skipUnless(IS_PRIVATE_TREE, "the public tree has no export manifest (bin/export-public removes it)")
    def test_the_public_export_keeps_it(self):
        entries = [re.sub(r"\s+#.*", "", l).split(None, 2)[-1].strip()
                   for l in MANIFEST.read_text().splitlines() if l.strip() and not l.startswith("#")]
        guide = "docs/deploy-public-server.md"
        for entry in entries:
            removed = entry == guide or (entry.endswith("/") and guide.startswith(entry))
            self.assertFalse(removed, f"the manifest removes the guide: {entry}")

    def test_never_exposes_the_lesto_port_or_basic_auth(self):
        # the Caddyfile has no basic_auth directive; the page names it only to say why it is absent
        block = re.search(r"```caddyfile\n(.*?)```", self.text, re.S).group(1)
        self.assertNotIn("basic_auth", block)
        self.assertIn("reverse_proxy 127.0.0.1:", block)

    def _code(self):
        files = [ROOT / "server.py", ROOT / "packaging" / "install.sh", *(ROOT / "lesto").rglob("*.py")]
        return "".join(p.read_text() for p in files)

    def _commands(self):
        """The `lesto ...` command lines of the page's bash blocks, with `sudo` and a leading `printf ... |` removed."""
        out = []
        for block in re.findall(r"```bash\n(.*?)```", self.text, re.S):
            for line in block.splitlines():
                line = re.sub(r"\s+#.*", "", line).strip()
                line = re.sub(r"^printf [^|]*\|\s*", "", line)
                m = re.match(r"(?:sudo )?lesto (.*)", line)
                if m:
                    out.append(m.group(1))
        return out

    def test_every_setting_it_names_is_read_by_the_code(self):
        code = self._code()
        for key in sorted(set(re.findall(r"\bLESTO_[A-Z_]+\b", self.text))):
            name = key[len("LESTO_"):]
            setup_key = name[len("SETUP_"):] if name.startswith("SETUP_") else None
            with self.subTest(key=key):
                self.assertTrue(key in code or f'"{name}"' in code or f"'{name}'" in code
                                or (setup_key and f'"{setup_key}"' in code), key)

    def test_every_lesto_command_it_shows_exists(self):
        cli = (ROOT / "lesto" / "cli.py").read_text()
        server = (ROOT / "server.py").read_text()
        commands = self._commands()
        self.assertGreater(len(commands), 10)
        for cmd in commands:
            words = cmd.split()
            with self.subTest(command=cmd):
                if words[0] in ("setup", "service", "snapshot", "restore"):
                    self.assertIn(f"lesto {words[0]}", cli)
                if words[0] in ("user", "token"):
                    self.assertRegex(server, rf'add_parser\("{words[1]}"')
                if words[0] == "service":
                    self.assertIn(words[1], "print install uninstall start stop restart status")
                for flag in re.findall(r"(?<!\S)--[a-z][a-z-]*", cmd):
                    self.assertIn(f'"{flag}"', server + (ROOT / "lesto" / "setup.py").read_text(), flag)

    def test_the_warning_codes_and_messages_it_names_exist(self):
        server = (ROOT / "server.py").read_text()
        for code in ("insecure_public_url", "broad_trusted_proxies", "rate_limited", "login burst", "access:"):
            with self.subTest(code=code):
                self.assertTrue(code in server or code in self._code(), code)

    def test_the_paths_of_the_install_are_the_services(self):
        layout = self._code()
        for path in ("/opt/lesto-venv", "/etc/lesto", "/var/lib/lesto", "/var/log/lesto", "-I -m lesto serve"):
            with self.subTest(path=path):
                self.assertIn(path, layout)

    def test_says_which_version_it_needs(self):
        # the server route is not in 0.6.10 or 0.6.11 (a security-only release); never "0.6.11 or newer"
        self.assertIn("a release newer than 0.6.11", self.text)
        self.assertIn("not in Lesto 0.6.10, and not in 0.6.11 either", self.text)
        self.assertIn("`lesto --version`", self.text)
        self.assertNotRegex(self.text, r"0\.6\.11 or (newer|later|above)")

    def test_has_no_internal_ticket_numbers(self):
        self.assertNotRegex(self.text, r"TKT-\d+")

    def test_covers_the_nits_of_the_qa_pass(self):
        for want in ("even the right password is refused", '"request_id"', "service token", "hash slots",
                     "Public web address (blank if none)", "Keep your current ssh session open",
                     "a GET: expect"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)
        self.assertNotIn("curl -I", self.text)

    def test_claims_no_verification_until_the_server_test_passed(self):
        # the VM run (TKT-298) is said exactly; the parts it could not cover stay named as unverified
        self.assertNotIn("Verified on: not yet", self.text)
        verified = self.text.split("## 12.")[1]
        for want in ("Debian 12 and Ubuntu 24.04", "arm64", "local virtual machines", "wheel and a release zip",
                     "PostgreSQL 15 and 16", "**Not verified:**", "A real domain", "Let's Encrypt", "exposure to the internet",
                     "x86_64", "SELinux", "`ufw`", "A release installed from PyPI"):
            with self.subTest(want=want):
                self.assertIn(want, verified)
        self.assertNotIn("real domain, verified", self.text)

    # ---- TKT-321: what the page says is what the code does -------------------------------------------------------
    def _source(self, *parts):
        return (ROOT.joinpath(*parts)).read_text()

    def test_the_burst_and_the_default_rates_are_the_code_s(self):
        rates = ratelimit.DEFAULTS
        self.assertEqual((rates["read"], rates["write"], rates["addr"]), (1200, 300, 6000))
        for kind, shown in (("read", 120), ("write", 30), ("addr", 600)):
            self.assertEqual(ratelimit.burst_of(rates[kind]), shown)
        for want in ("30 writes at once, then 5 a", "120 reads at once, then 20 a", "600 requests at once, then",
                     "| 1200 |", "| 300 |", "| 6000 |", "do not retry", "no `RateLimit-*` headers"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)
        self.assertEqual(rates["write"] // 60, 5)
        self.assertEqual(rates["read"] // 60, 20)

    def test_the_slow_lane_numbers_are_the_code_s(self):
        m = re.search(r"SLOW_LIMIT, SLOW_WINDOW, SLOW_WAIT = (\d+), ([\d.]+), ([\d.]+)", self._source("lesto", "accounts.py"))
        limit, window, wait = int(m.group(1)), float(m.group(2)), float(m.group(3))
        self.assertEqual(wait, 10.0)
        self.assertEqual(limit + 1 + int(window / wait) - 1, 16)  # the guesses a minute the page promises
        self.assertIn("no more than about 16 passwords a minute", self.text)
        self.assertIn("until 10 seconds after the latest wrong guess", self.text)

    def test_the_token_rules_are_the_code_s(self):
        v1 = self._source("lesto", "api", "v1.py")
        for name, fmt in (("MAX_MEMBER_TOKEN_DAYS", "{} days ahead"), ("MAX_TOKEN_DAYS", "{} days"),
                          ("DEAD_TOKEN_TAIL", "newest {}")):
            value = re.search(rf"^{name} = (\d+)", v1, re.M).group(1)
            with self.subTest(name=name):
                self.assertIn(fmt.format(value), self.text)
        self.assertIn("MAX_TOKENS_PER_USER", self._source("server.py"))
        accounts = self._source("lesto", "accounts.py")
        names = re.search(r"RESERVED_NAMES = frozenset\(\{([^}]*)\}\)", accounts).group(1)
        for name in re.findall(r'"([a-z]+)"', names):
            with self.subTest(reserved=name):
                self.assertIn(f"`{name}`", self.text)

    def test_the_file_modes_and_the_umask_are_the_code_s(self):
        server = self._source("server.py")
        self.assertIn("PRIVATE_UMASK = 0o077", server)
        self.assertIn("LOG_MODE = 0o640", server)
        self.assertIn("`LESTO_UMASK`", self.text)
        for want in ("`0700`", "`0600`", "`server.log` is `0640`", "`chmod 700`", "`data_dir_open`"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)

    def test_every_warning_code_it_names_is_a_code_of_the_server(self):
        server = self._source("server.py")
        codes = set(re.findall(r"^\| .*\| `([a-z_]+)` \|$", self.text.split("**Warnings.**")[1].split("The server still starts")[0], re.M))
        self.assertEqual(codes, {"insecure_public_url", "broad_trusted_proxies", "data_dir_open", "test_seams",
                                 "proxied_requests_refused", "settings_file_missing"})
        for code in codes:
            with self.subTest(code=code):
                self.assertIn(f'"{code}"', server)

    def test_the_first_admin_command_is_the_one_the_409_and_the_login_page_print(self):
        shown = "lesto user add NAME --admin --local"
        self.assertIn(shown, self._source("lesto", "api", "v1.py"))
        self.assertIn(shown, self._source("static", "js", "login.js"))
        self.assertIn(shown, self.text)
        self.assertIn("sudo lesto setup --first-admin", self.text)
        self.assertIn("sudo lesto user add NAME --admin --local", self._source("lesto", "first_admin.py"))

    def test_both_known_gaps_of_token_free_mode_are_named(self):
        for want in ("two known gaps", "`proxy_http_version 1.1`", "anything.ts.net", "Tailscale Funnel's own header"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)
        accounts = self._source("lesto", "accounts.py")
        for header in re.findall(r'"([A-Za-z-]+)"', accounts.split("PROXY_HEADERS = (")[1].split(")")[0]):
            with self.subTest(header=header):
                self.assertIn(f"`{header}`", self.text)
        self.assertIn('FUNNEL_HEADER = "Tailscale-Funnel-Request"', accounts)

    def test_disable_and_enable_are_described_as_the_code_does_them(self):
        accounts = self._source("lesto", "accounts.py")
        self.assertIn("tx.sessions.delete_for_user(user[\"id\"])", accounts)  # disable ends the sessions
        self.assertNotIn("tokens.revoke", accounts.split("def set_disabled")[1].split("def set_role")[0])
        for want in ("**Disable is not revoke.**", "brings every token", "A revoked token stays revoked"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)

    def test_the_client_side_notes_match_the_clients(self):
        for client in (self._source("bin", "lesto"), self._source("mcp_server.py")):
            self.assertNotIn("ssl", client.lower())  # no TLS switch of its own: the default context and its trust
            self.assertIn("path = os.path.expanduser(name)", client)  # `~` yes; a relative path stays relative
        self.assertIn("SSL_CERT_FILE", self.text)
        self.assertIn("is an absolute path", self.text)

    def test_the_vm_run_corrections_are_in(self):
        for want in ("no confirmation step", "`none`", "sudo lesto service stop", "ln -sfn", "umask 022", "`host_not_allowed`",
                     "from <address>", "[SSL: CERTIFICATE_VERIFY_FAILED]", "default_server", "systemctl restart lesto",
                     "Set `LESTO_PUBLIC_URL` before the proxy is started", "`X-Real-IP`"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)
        self.assertIn("login failed for", self._source("lesto", "api", "v1.py"))
        self.assertIn('code="host_not_allowed"', self._source("lesto", "api", "v1.py"))
        self.assertIn("logs to {LOG_FILE} from here on", self._source("server.py"))
        self.assertIn("StandardOutput=journal", self._source("lesto", "service.py"))
        self.assertIn("Stop the service", self._source("lesto", "setup.py"))
        self.assertIn("Via", self.text)

    def test_statuses_and_login_limits_are_the_code_s(self):
        v1 = self._source("lesto", "api", "v1.py")
        # the login answers 409 while no account exists; the quoted line says so and the code raises it
        self.assertRegex(v1, r'raise ApiError\(409, "this server has no user accounts yet')
        self.assertIn("**the login itself answers `409`**", self.text)
        # a bucket that is empty answers 429; the guide's 31st write gets it
        self.assertRegex(v1, r"raise ApiError\(429, verdict\.message\(\)")
        self.assertIn("gets `429` on the 31st", self.text)
        self.assertEqual(ratelimit.burst_of(ratelimit.DEFAULTS["write"]) + 1, 31)
        pair, addr = re.search(r"PAIR_LIMIT, ADDRESS_LIMIT = (\d+), (\d+)", self._source("lesto", "accounts.py")).groups()
        self.assertIn(f"- {pair} wrong passwords for one name from one address, or {addr} from one address", self.text)

    def test_the_verified_claims_stay_within_what_ran(self):
        self.assertNotIn("rate limits were run", self.text)
        self.assertNotIn("were exercised in the VM run", self.text)
        self.assertIn("per-token burst (30 writes, 120 reads) on Linux", self.text)
        self.assertIn("arm64 only; x86_64 was not run", self.text)
        # the danger paragraph stands before the first proxy is installed or started
        self.assertLess(self.text.index("Read this before you start or reload any proxy"), self.text.index("### Caddy"))
        self.assertLess(self.text.index("Read this before you start or reload any proxy"),
                        self.text.index("sudo systemctl reload caddy"))

    def test_the_machine_s_own_names_are_said(self):
        server = self._source("server.py")
        self.assertIn('short + ".local"', server)
        self.assertIn("The machine's own names", self.text)


if __name__ == "__main__":
    unittest.main()
