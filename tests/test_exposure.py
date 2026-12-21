"""Safe default exposure (TKT-57): loopback by default, refuse other binds unless BATON_ALLOW_REMOTE=1, then warn."""
import contextlib
import json
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.request

from harness import PYTHON, ROOT, Server, clean_env, load_server_module
from test_ui_logic import UiLogicTestCase


def lan_ip():
    """A non-loopback IPv4 address of this machine, or None (a UDP connect sends no packets)."""
    try:
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as s:
            s.connect(("192.0.2.1", 9))
            ip = s.getsockname()[0]
    except OSError:
        return None
    return None if ip.startswith("127.") or ip == "0.0.0.0" else ip


class HostServer(Server):
    """A throwaway server on the BATON_HOST given in extra_env (the harness pins 127.0.0.1)."""

    @property
    def url(self):
        host = self.extra_env["BATON_HOST"]
        return f"http://{'127.0.0.1' if host == 'localhost' else host}:{self.port}"

    def env(self):
        return clean_env(BATON_PORT=self.port, BATON_DB=self.db, LESTO_DATA_DIR=self.dir, **self.extra_env)


def run_refused(host):
    """Start server.py on `host` without BATON_ALLOW_REMOTE; it must exit on its own. Returns (code, output, dir)."""
    srv = HostServer(extra_env={"BATON_HOST": host})
    try:
        r = subprocess.run([PYTHON, "-u", str(ROOT / "server.py")], cwd=srv.dir, env=srv.env(),
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout + r.stderr, sorted(p.name for p in srv.dir.iterdir())
    finally:
        srv.cleanup()


class Loopback(unittest.TestCase):
    def test_default_and_loopback_binds_do_not_warn(self):
        for host in ("127.0.0.1", "localhost"):
            with self.subTest(host=host):
                srv = HostServer(extra_env={"BATON_HOST": host})
                self.addCleanup(srv.cleanup)
                srv.start()
                self.assertIs(srv.get("/api/health")["exposed"], False)
                self.assertNotIn("WARNING", srv.log())
                self.assertNotIn("refusing", srv.log())

    def test_is_loopback(self):
        tmp = tempfile.mkdtemp(prefix="baton-test-")
        self.addCleanup(shutil.rmtree, tmp, True)
        mod = load_server_module(tmp)
        self.assertFalse(mod.EXPOSED)  # default BATON_HOST
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST.", "::1", "[::1]"):
            with self.subTest(host=host):
                self.assertTrue(mod.is_loopback(host))
        for host in ("", "0.0.0.0", "::", "192.168.1.20", "10.0.0.5", "fe80::1", "no-such-host.invalid"):
            with self.subTest(host=host):
                self.assertFalse(mod.is_loopback(host))


class Refusal(unittest.TestCase):
    def test_wildcard_without_flag_refuses_before_binding_or_touching_the_db(self):
        for host in ("0.0.0.0", "::"):
            with self.subTest(host=host):
                start = time.time()
                code, out, files = run_refused(host)
                self.assertEqual(code, 2, out)
                self.assertLess(time.time() - start, 20)
                self.assertIn("refusing to listen", out)
                self.assertIn("LESTO_ALLOW_REMOTE=1", out)
                self.assertIn("README: Remote access", out)
                self.assertNotIn("lesto.db", files)  # the DB was never created

    def test_lan_ip_without_flag_refuses(self):
        ip = lan_ip()
        if not ip:
            self.skipTest("no non-loopback IPv4 address")
        code, out, files = run_refused(ip)
        self.assertEqual(code, 2, out)
        self.assertIn(f"refusing to listen on {ip}:", out)
        self.assertNotIn("lesto.db", files)


class RemoteWithFlag(unittest.TestCase):
    def test_lan_ip_with_flag_runs_and_warns(self):
        ip = lan_ip()
        if not ip:
            self.skipTest("no non-loopback IPv4 address")
        srv = HostServer(extra_env={"BATON_HOST": ip, "BATON_ALLOW_REMOTE": "1"})
        self.addCleanup(srv.cleanup)
        srv.start()
        # off loopback, tokens are required (TKT-84): health answers anyone, but its details need a token
        self.assertNotIn("exposed", srv.get("/api/health"))
        self.assertEqual(srv.request("GET", "/api/projects")[0], 401)
        r = subprocess.run([PYTHON, str(ROOT / "server.py"), "token", "create", "lan", "--scope", "read", "--local"],
                           env=srv.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        req = urllib.request.Request(srv.url + "/api/health", headers={"Authorization": f"Bearer {r.stdout.strip()}"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertIs(json.loads(resp.read())["exposed"], True)
        log = srv.log()
        self.assertIn("auth: a login or a token is required (the bind is not loopback)", log)
        warning = [line for line in log.splitlines() if "WARNING:" in line]
        self.assertGreaterEqual(len(warning), 4, log)  # multi-line, hard to miss
        self.assertIn(f"listening on {ip}:{srv.port}", log)
        self.assertIn("The web board asks for a login", log)   # it has one since TKT-245
        self.assertNotIn("no login yet", log)
        self.assertNotIn("refusing", log)


class Banner(UiLogicTestCase):
    MODULES = ("api",)  # healthBanner lives in static/js/api.js (TKT-132)

    def test_health_banner(self):
        out = self.js(r"""print(JSON.stringify([
          healthBanner({ exposed: false, backups: { warnings: [] } }),
          healthBanner({ exposed: true, backups: { warnings: ['mirror <failing>'] } }),
          healthBanner(null),
        ]));""")
        self.assertEqual(out[0], "")
        self.assertIn("This board has no login and is reachable from your network.", out[1])
        self.assertIn("mirror &lt;failing&gt;", out[1])
        self.assertLess(out[1].index("Exposed"), out[1].index("Backup"))
        self.assertIn("not reachable", out[2])


if __name__ == "__main__":
    unittest.main()
