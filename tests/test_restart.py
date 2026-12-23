"""bin/restart (TKT-265) on throwaway servers: temp dirs, random ports, never data/ or 7777.

It may only stop the server of this checkout and this instance: the process that holds <data dir>/lesto.lock,
listens and runs this checkout's server.py. `systemctl` and `uname` are stubs first on PATH and HOME is a temp
dir, so no real service is ever asked or touched.
"""
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from harness import PYTHON, ROOT, Server, assert_safe, clean_env, free_port, other_case, sqlite_only

RESTART = ROOT / "bin" / "restart"
# Holds <argv[2]> the way a server holds its instance lock, and listens on <argv[1]>: everything a server of this
# instance does, except running this checkout's server.py.
DECOY = """import fcntl, socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
if len(sys.argv) > 2:
    fh = open(sys.argv[2], "a"); fcntl.flock(fh, fcntl.LOCK_EX)
print("ready", flush=True); time.sleep(120)
"""


def stub(path, body):
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@sqlite_only("the instance is a temp SQLite file")
@unittest.skipUnless(shutil.which("lsof") and shutil.which("curl"), "bin/restart needs lsof and curl")
class BinRestart(unittest.TestCase):
    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-restart-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stubs, self.home, self.calls = self.tmp / "stubs", self.tmp / "home", self.tmp / "calls.log"
        self.stubs.mkdir()
        self.home.mkdir()
        self.calls.touch()
        self.systemd(enabled=False)
        self.srv = Server(dialect="sqlite")
        self.addCleanup(self.srv.cleanup)

    def systemd(self, enabled):
        stub(self.stubs / "systemctl", f'echo "systemctl $*" >> "{self.calls}"\n'
             f'[ "$2" = is-enabled ] && exit {0 if enabled else 1}\nexit 0\n')

    def env(self, port=None):
        """What a shell running bin/restart has: the instance (LESTO_DB), and a port only when given."""
        env = clean_env(PATH=f"{self.stubs}:{os.environ['PATH']}", HOME=str(self.home), XDG_CONFIG_HOME="",
                        **self.srv.isolation_env(), **({"LESTO_PORT": port} if port else {}))
        self.assertEqual(shutil.which("systemctl", path=env["PATH"]), str(self.stubs / "systemctl"))
        return env

    def restart(self, port=None, script=RESTART):
        return subprocess.run(["/bin/bash", str(script)], env=self.env(port), cwd=self.tmp,
                              capture_output=True, text=True, timeout=120)

    def keep_alive(self):
        """launchd's KeepAlive in miniature."""
        halt = threading.Event()

        def loop():
            while not halt.wait(0.1):
                if self.srv.proc is not None and self.srv.proc.poll() is not None:
                    self.srv.proc = self.srv.spawn()

        thread = threading.Thread(target=loop, daemon=True)
        thread.start()

        def stop():
            halt.set()
            thread.join(5)

        self.addCleanup(stop)   # runs before the server's cleanup

    def decoy(self, port, lock=None):
        p = subprocess.Popen([PYTHON, "-c", DECOY, str(port), *([str(lock)] if lock else [])],
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.assertEqual(p.stdout.readline().strip(), "ready")
        return p

    def assert_restarted(self, r, old):
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr + self.srv.log())
        self.assertNotEqual(self.srv.proc.pid, old)
        self.assertIn(f"restarted (pid {old} -> {self.srv.proc.pid})", r.stdout)

    def test_the_port_from_config_env(self):
        (self.srv.dir / "config.env").write_text(f"LESTO_PORT={self.srv.port}\n")
        self.srv.start()
        self.keep_alive()
        old = self.srv.proc.pid
        self.assert_restarted(self.restart(), old)

    def test_a_port_changed_since_the_server_started(self):
        """The old process still listens on the old port; the new one takes the port now in config.env."""
        first, second = self.srv.port, free_port()
        self.srv.start()
        (self.srv.dir / "config.env").write_text(f"LESTO_PORT={second}\n")
        base = self.srv.env

        def env_without_port():
            e = base()
            del e["LESTO_PORT"]   # as under launchd: the port comes from config.env
            return e

        self.srv.env = env_without_port
        self.keep_alive()
        old = self.srv.proc.pid
        self.assertNotEqual(first, second)
        self.assert_restarted(self.restart(), old)

    def test_another_program_on_the_configured_port_is_left_alone(self):
        self.srv.start()
        self.keep_alive()
        other = self.decoy(free_port())
        old = self.srv.proc.pid
        self.assert_restarted(self.restart(port=int(other.args[3])), old)
        self.assertIsNone(other.poll(), "another program was killed")

    def test_nothing_of_ours_running(self):
        other = self.decoy(free_port())
        r = self.restart(port=int(other.args[3]))
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("nothing was stopped", r.stdout)
        self.assertIn("another program listens", r.stdout)
        self.assertIsNone(other.poll())

    def test_a_holder_of_the_lock_that_is_not_this_checkouts_server_is_left_alone(self):
        other = self.decoy(free_port(), lock=self.srv.dir / "lesto.lock")
        r = self.restart()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("nothing was stopped", r.stdout)
        self.assertIsNone(other.poll())

    def test_another_checkout_does_not_stop_this_server(self):
        fake = self.tmp / "other"
        (fake / "bin").mkdir(parents=True)
        for name in ("restart", "service-lib.sh"):
            shutil.copy2(ROOT / "bin" / name, fake / "bin" / name)
        stub(fake / "bin" / "lesto", f'echo "lock={self.srv.dir}/lesto.lock"; echo "port={self.srv.port}"\n')
        self.srv.start()
        r = self.restart(script=fake / "bin" / "restart")
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIsNone(self.srv.proc.poll(), "another checkout's server was stopped")

    @unittest.skipUnless(other_case(ROOT), "needs a disk that ignores letter case (macOS)")
    def test_the_checkout_path_typed_in_another_letter_case(self):
        """TKT-269: `pwd -P` keeps the case that was typed, so the path differed as text from the server's."""
        self.srv.start()
        self.keep_alive()
        old = self.srv.proc.pid
        self.assert_restarted(self.restart(script=other_case(ROOT) / "bin" / "restart"), old)

    def test_which_command_lines_run_this_checkouts_server(self):
        """The shared check (bin/service-lib.sh) compares folders, not text: a path with spaces, a symlink to the
        checkout and another letter case are this checkout; a neighbour, a missing folder and a relative path are
        not."""
        ours, other = self.tmp / "my checkout", self.tmp / "my checkout 2"
        ours.mkdir()
        other.mkdir()
        (self.tmp / "link").symlink_to(ours)
        yes = [f"python3 -u {ours}/server.py", f"/usr/bin/python3 {self.tmp}/link/server.py",
               f"{ours}/.venv/bin/python -u {ours}/server.py --flag"]
        if other_case(ours):
            yes.append(f"python3 -u {other_case(ours)}/server.py")
        no = [f"python3 -u {other}/server.py", f"python3 -u {self.tmp}/gone/server.py", "python3 -u server.py",
              f"python3 -u {ours}/other.py", f"python3 {ours}", f"python3 -u {self.tmp}/my/server.py", ""]
        script = 'DIR="$1"; . "$2"; shift 2; for c in "$@"; do cmd_runs_our_server "$c"; printf "%s " $?; done'
        r = subprocess.run(["/bin/bash", "-c", script, "bash", str(ours), str(ROOT / "bin" / "service-lib.sh"),
                            *yes, *no], cwd=self.tmp, env=self.env(), capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stdout.split(), ["0"] * len(yes) + ["1"] * len(no), r.stderr)

    def test_another_instance_of_this_checkout_is_left_alone(self):
        neighbour = Server(dialect="sqlite")
        self.addCleanup(neighbour.cleanup)
        neighbour.start()
        r = self.restart(port=neighbour.port)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIsNone(neighbour.proc.poll())

    def test_a_refused_database_setting_stops_nothing(self):
        self.srv.start()
        (self.srv.dir / "config.env").write_text("LESTO_DB_TYPE=nonsense\n")
        r = self.restart()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("nothing was stopped", r.stdout)
        self.assertIsNone(self.srv.proc.poll())

    def linux(self, checkout, name="baton.service"):
        """A systemd user unit, enabled, that runs `checkout`."""
        self.systemd(enabled=True)
        stub(self.stubs / "uname", "echo Linux\n")
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / name).write_text(f'[Service]\nWorkingDirectory={checkout}\nExecStart="{checkout}/bin/start"\n')

    def test_linux_restarts_the_unit_of_this_checkout(self):
        self.linux(ROOT.resolve())
        self.srv.start()
        r = self.restart(port=self.srv.port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemctl --user restart baton.service", self.calls.read_text())

    def test_health_is_checked_without_curl(self):
        """A clean Debian has no curl (TKT-240): here one that only fails stands for that."""
        stub(self.stubs / "curl", f'echo "curl $*" >> "{self.calls}"\nexit 127\n')
        self.linux(ROOT.resolve())
        self.srv.start()
        r = self.restart(port=self.srv.port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("curl", self.calls.read_text())

    def test_linux_restarts_the_unit_of_a_new_install(self):
        self.linux(ROOT.resolve(), "lesto-checkout.service")
        self.srv.start()
        r = self.restart(port=self.srv.port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemctl --user restart lesto-checkout.service", self.calls.read_text())
        self.assertNotIn("restart baton.service", self.calls.read_text())

    @unittest.skipUnless(other_case(ROOT), "needs a disk that ignores letter case (macOS)")
    def test_linux_restarts_a_unit_whose_path_is_in_another_letter_case(self):
        self.linux(other_case(ROOT))
        self.srv.start()
        r = self.restart(port=self.srv.port)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("systemctl --user restart baton.service", self.calls.read_text())

    def test_linux_leaves_another_checkouts_unit_alone(self):
        self.linux(self.tmp / "elsewhere")
        r = self.restart()
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("is not this checkout's", r.stdout)
        self.assertNotIn("restart", self.calls.read_text())


if __name__ == "__main__":
    unittest.main()
