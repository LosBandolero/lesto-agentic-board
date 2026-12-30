"""docs/operating.md (TKT-76): the operator guide stays true to the code it describes.

Its links resolve, the scripts it tells people to run exist, the settings it lists are ones the server reads, it
covers what the ticket asks for, and it never points the mirror at a synced cloud folder (TKT-64).
"""
import re
import unittest

from harness import ROOT

DOC = ROOT / "docs" / "operating.md"


class OperatingGuide(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = DOC.read_text()

    def test_relative_links_resolve(self):
        for target in re.findall(r"\]\((?!https?://|#)([^)#]+)(?:#[^)]*)?\)", self.text):
            with self.subTest(link=target):
                self.assertTrue((DOC.parent / target).resolve().exists(), target)

    def test_anchors_in_the_contents_exist(self):
        headings = {re.sub(r"[^a-z0-9 -]", "", h.lower()).replace(" ", "-")
                    for h in re.findall(r"^#{2,3} (.+)$", self.text, re.M)}
        for anchor in re.findall(r"\]\(#([^)]+)\)", self.text):
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, headings)

    def test_the_scripts_it_names_exist(self):
        # a checkout's bin/<script>; /opt/lesto-venv/bin/pip is a venv's own (TKT-310)
        for script in sorted(set(re.findall(r"(?<!-venv/)\bbin/([a-z][a-z-]+)", self.text))):
            with self.subTest(script=script):
                self.assertTrue((ROOT / "bin" / script).exists(), f"bin/{script}")

    def test_the_settings_it_names_are_read_by_the_server(self):
        code = "".join(p.read_text() for p in [ROOT / "server.py", *(ROOT / "lesto").rglob("*.py")])
        for key in sorted(set(re.findall(r"\bLESTO_[A-Z_]+\b", self.text))):
            with self.subTest(key=key):
                name = key[len("LESTO_"):]
                self.assertTrue(key in code or f'"{name}"' in code or f"'{name}'" in code, key)

    def test_covers_the_acceptance_criteria(self):
        for want in ("bin/install-service", "systemd", "LaunchDaemon", "logs/server.log", "config.env",
                     "synchronous=FULL", "integrity", "tiered", "LESTO_MIRROR_DIR", "bin/restore",
                     "pre-migrate snapshot", "pipx upgrade", "Tailscale", "Caddy", "nginx", "basic_auth",
                     "auth_basic", "no built-in login",
                     "lesto user add", "LESTO_PUBLIC_URL", "open internet", "-Authorization"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)

    def test_documents_the_installer_and_its_layout(self):
        for want in ("install.sh", "uninstall.sh", "--purge", "--dry-run", "--yes", "lesto setup", "lesto service",
                     "/var/lib/lesto", "/etc/lesto/config.env", "/var/log/lesto", "_lesto", "LESTO_CONFIG_FILE",
                     "7654", "sudo lesto service stop", "preupgrade-", "--wait", "never touches `lesto.service`",
                     "TKT-199", "/opt/lesto.prev", "/opt/lesto.failed", "DROP DATABASE", "no migration ran"):
            with self.subTest(want=want):
                self.assertIn(want, self.text)
        self.assertNotIn("no service\ninstaller", self.text)
        self.assertNotIn("systemctl --user stop <unit>", self.text)

    def test_never_sends_a_checkout_to_commands_that_only_the_package_has(self):
        self.assertNotRegex(self.text, r"(?<!-venv/)bin/lesto (service|setup)")   # a venv's lesto is the package
        cli = (ROOT / "lesto" / "cli.py").read_text()
        for sub in ("service", "setup", "snapshot", "restore"):
            self.assertIn(f'"{sub}"', cli)
        self.assertTrue((ROOT / "packaging" / "install.sh").exists())

    def test_the_mirror_is_any_folder_never_a_cloud_drive(self):
        for bad in ("icloud", "mobile documents", "clouddocs", "dropbox", "google drive", "onedrive"):
            self.assertNotIn(bad, self.text.lower())
        self.assertIn("external disk", self.text)
        self.assertIn("NAS", self.text)


if __name__ == "__main__":
    unittest.main()
