"""One release version (TKT-67): the VERSION file, reported by the server, the CLI, the MCP server and the UI."""
import json
import re
import subprocess
import unittest

from harness import PYTHON, ROOT, ServerTestCase, clean_env

VERSION = (ROOT / "VERSION").read_text().strip()


class VersionFile(unittest.TestCase):
    def test_is_semver(self):
        self.assertRegex(VERSION, r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")


class Reported(ServerTestCase):
    def test_health_and_meta_version_is_the_package_version(self):
        health, meta = self.srv.get("/api/health"), self.srv.get("/api/meta")
        self.assertEqual(health["version"], VERSION)
        self.assertEqual(meta["version"], VERSION)
        # the file hash stays, separately, as the build stamp the page reloads on
        self.assertRegex(health["build"], r"^[0-9a-f]{12}$")
        self.assertEqual(meta["build"], health["build"])
        self.assertNotEqual(health["build"], VERSION)

    def test_startup_log_names_the_version(self):
        self.assertIn(f"Lesto {VERSION} running at", self.srv.log())

    def test_cli_version(self):
        for name in ("lesto", "baton", "tk"):  # baton and tk are symlinks: the version is found through them
            with self.subTest(name=name):
                r = subprocess.run([str(ROOT / "bin" / name), "--version"], capture_output=True, text=True,
                                   env=clean_env(LESTO_URL=self.srv.url), timeout=30)
                self.assertEqual((r.returncode, r.stdout.strip()), (0, f"lesto {VERSION}"))

    def test_mcp_server_info(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        out = subprocess.run([PYTHON, str(ROOT / "mcp_server.py")], input=json.dumps(msg) + "\n",
                             env=clean_env(LESTO_URL=self.srv.url), capture_output=True, text=True, timeout=30).stdout
        self.assertEqual(json.loads(out)["result"]["serverInfo"], {"name": "lesto", "version": VERSION})

    def test_page_shows_the_version(self):
        _, body = self.srv.request("GET", "/")
        html = body.decode()
        self.assertIn('id="appVersion"', html)
        for path in ("/static/js/main.js", "/static/js/api.js"):  # the entry point and the network layer (TKT-133)
            _, script = self.srv.request("GET", path)
            html += script.decode()
        self.assertRegex(html, r"noteVersion\(state\.META\.build\)")  # META lives in state.js (TKT-130)
        self.assertRegex(html, r"noteVersion\(h\.build\)")
        self.assertIsNone(re.search(r"noteVersion\((state\.META|h)\.version\)", html))


if __name__ == "__main__":
    unittest.main()
