"""A stop request is never lost (TKT-348): SIGTERM and Ctrl-C only record it, and the accept loop acts on it.

Until then the handler raised KeyboardInterrupt at whichever statement the main thread was at. Inside Thread.start()
of the accept loop Python turns that into RuntimeError('release unlocked lock'); socketserver logged it as a failed
request and the server went on serving until it was killed, with no shutdown snapshot.
"""
import dis
import os
import shutil
import signal
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from harness import PYTHON, Server, load_server_module

DRIVER = Path(__file__).resolve().parent / "stop_in_thread_start.py"
FAILING_SNAPSHOT = Path(__file__).resolve().parent / "failing_shutdown_snapshot.py"
STOP_LIMIT = 10   # seconds a server may take to exit after the signal; harness.Server.stop() kills at 15


class InterruptedServer(Server):
    """A server whose next connection, once arm() was called, gets `sig` inside Thread.start() of the accept loop."""

    def __init__(self, sig, **kwargs):
        super().__init__(**kwargs)
        self.sig = sig
        self.armed = self.dir / "armed"

    def spawn(self):
        with open(self.log_path, "a") as log:
            return subprocess.Popen([PYTHON, "-u", str(DRIVER), self.sig.name, str(self.armed)], cwd=self.dir,
                                    env=self.env(), stdout=log, stderr=subprocess.STDOUT)

    def arm(self):
        self.armed.write_text("")


class SignalInsideThreadStart(unittest.TestCase):
    """Deterministic: tests/stop_in_thread_start.py raises the signal at the statement where it landed in TKT-348.
    Before the fix this failed on every Python tried (3.10, 3.13, 3.15), not only on 3.10."""

    def stopped_by(self, sig):
        srv = InterruptedServer(sig)
        self.addCleanup(srv.cleanup)
        srv.start()
        self.assertEqual(srv.request("POST", "/api/projects", {"key": "ST", "name": "Stop"})[0], 201)
        snapshots = len(srv.snapshots())
        srv.arm()
        with socket.socket() as client:   # the connection whose thread start is interrupted
            client.settimeout(STOP_LIMIT)
            client.connect(("127.0.0.1", srv.port))
            try:
                code = srv.proc.wait(timeout=STOP_LIMIT)
            except subprocess.TimeoutExpired:
                self.fail(f"the server ignored {sig.name} raised inside Thread.start(); its log:\n{srv.log()}")
        log = srv.log()
        self.assertFalse(srv.armed.exists(), "the signal was never raised: the driver no longer finds its place")
        self.assertEqual(code, 0, log)
        self.assertNotIn("Traceback", log)
        self.assertNotIn("Exception occurred", log)
        if srv.dialect == "sqlite":   # the shutdown steps ran: the project is in a snapshot taken on the way out
            self.assertEqual(len(srv.snapshots()), snapshots + 1, log)

    def test_sigterm(self):
        self.stopped_by(signal.SIGTERM)

    def test_ctrl_c(self):
        self.stopped_by(signal.SIGINT)

    def test_ctrl_c_when_the_test_run_itself_has_sigint_ignored(self):
        """TKT-349: four `bin/test --part K/4 &` jobs of a script start with SIGINT ignored, and so does a run under
        nohup. The server they start inherits that and rightly leaves it ignored (Handlers below), so test_ctrl_c
        saw "the server ignored SIGINT" in every such run. The driver now starts the server as a terminal does.
        SIGTERM needs nothing of the kind: its handler is installed whatever the signal was before."""
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        signal.signal(signal.SIGINT, signal.SIG_IGN)   # inherited by the server across exec
        self.stopped_by(signal.SIGINT)

    def test_sigterm_when_the_test_run_has_both_signals_ignored(self):
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        self.stopped_by(signal.SIGTERM)


class StopUnderLoad(unittest.TestCase):
    """The statistical side: connections arrive all the time, so the signal lands in the accept loop's busiest
    statements. Every stop must end the process."""
    ROUNDS = 12

    def test_every_sigterm_stops_a_server_that_is_accepting_connections(self):
        srv = Server()
        self.addCleanup(srv.cleanup)
        halt = threading.Event()

        def hammer():
            get = f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{srv.port}\r\nConnection: close\r\n\r\n".encode()
            while not halt.is_set():
                try:
                    with socket.create_connection(("127.0.0.1", srv.port), timeout=2) as s:
                        s.sendall(get)
                        while s.recv(4096):
                            pass
                except OSError:   # the server is stopping or starting
                    time.sleep(0.005)

        clients = [threading.Thread(target=hammer, daemon=True) for _ in range(4)]
        for t in clients:
            t.start()
        self.addCleanup(lambda: [t.join(10) for t in clients])
        self.addCleanup(halt.set)
        took = []
        for n in range(self.ROUNDS):
            srv.start()
            time.sleep(0.05 + 0.013 * n)   # a different moment of the load each round
            t0 = time.monotonic()
            srv.proc.send_signal(signal.SIGTERM)
            try:
                code = srv.proc.wait(timeout=STOP_LIMIT)
            except subprocess.TimeoutExpired:
                self.fail(f"round {n + 1} of {self.ROUNDS}: still serving {STOP_LIMIT} s after SIGTERM; log:\n"
                          f"{srv.log()}")
            took.append(time.monotonic() - t0)
            self.assertEqual(code, 0, srv.log())
            srv.proc = None
        log = srv.log()
        for lost in ("KeyboardInterrupt", "release unlocked lock", "Semaphore released too many times"):
            self.assertNotIn(lost, log)   # how a lost stop looked in the log
        self.assertEqual(len(took), self.ROUNDS)


def flood(proc, sig, limit=STOP_LIMIT):
    """Send `sig` as fast as this process can until `proc` is gone: the first one stops the server, the rest land
    in its shutdown steps and in the exit after them. Returns the exit status, None if it is still running."""
    deadline = time.monotonic() + limit
    while proc.poll() is None and time.monotonic() < deadline:
        proc.send_signal(sig)
    return proc.poll()


class SignalsAfterTheShutdown(unittest.TestCase):
    """TKT-349: a flood of stop signals. One that arrived when the shutdown steps were done, while Python was
    exiting (it has put the default actions back by then), killed the process: exit status -15 or -2 where a
    script or a monitor expects 0. And on Python 3.10 on Linux the handlers of a flood nested until RecursionError,
    which was raised into the shutdown steps. How deep handlers nest depends on how fast this process sends and
    that one handles, so passing here is not the proof of the second: Handlers below is, on every platform."""
    ROUNDS = 8

    def flooded(self, sig):
        srv = Server()
        self.addCleanup(srv.cleanup)
        for n in range(self.ROUNDS):
            srv.start()
            self.assertEqual(srv.request("POST", "/api/projects", {"key": f"F{n}", "name": "Flood"})[0], 201)
            self.assertEqual(flood(srv.proc, sig), 0, f"round {n + 1} of {self.ROUNDS}:\n{srv.log()}")
            srv.proc = None
        log = srv.log()
        self.assertNotIn("Traceback", log)
        self.assertNotIn("RecursionError", log)
        if srv.dialect == "sqlite":   # every round's shutdown snapshot was taken, whole
            self.assertEqual(log.count("backup (shutdown) -> "), self.ROUNDS, log)

    def test_a_shutdown_step_that_fails_ends_with_its_own_error_and_not_with_a_signal_death(self):
        """Seen once on a starved machine: "database is locked" at the shutdown snapshot. The signals were
        ignored by the last statement of the shutdown, which was then never reached, and the flood killed the
        exiting process (status -15). They are ignored before the first step now. The failed step still ends the
        process with a traceback and status 1, as it did."""
        srv = Server(dialect="sqlite")   # the snapshot is SQLite's shutdown step
        self.addCleanup(srv.cleanup)
        armed = srv.dir / "armed"
        srv.spawn = lambda: self.spawn_failing(srv, armed)
        for n in range(3):
            srv.start()
            self.assertEqual(srv.request("POST", "/api/projects", {"key": f"L{n}", "name": "Locked"})[0], 201)
            armed.write_text("")
            self.assertEqual(flood(srv.proc, signal.SIGTERM), 1, f"round {n + 1}:\n{srv.log()}")
            srv.proc = None
            armed.unlink()
        log = srv.log()
        self.assertEqual(log.count("sqlite3.OperationalError: database is locked"), 3, log)
        self.assertNotIn("RecursionError", log)

    def spawn_failing(self, srv, armed):
        with open(srv.log_path, "a") as log:
            return subprocess.Popen([PYTHON, "-u", str(FAILING_SNAPSHOT), str(armed)], cwd=srv.dir, env=srv.env(),
                                    stdout=log, stderr=subprocess.STDOUT)

    def test_a_flood_of_sigterm_still_ends_with_exit_status_0(self):
        self.flooded(signal.SIGTERM)

    def test_a_flood_of_ctrl_c_still_ends_with_exit_status_0(self):
        # The servers must start as a terminal starts them, also in a run that has SIGINT ignored (see above).
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))
        signal.signal(signal.SIGINT, signal.default_int_handler)
        self.flooded(signal.SIGINT)


class InProcess(unittest.TestCase):
    """A BoundedServer in this process. What stop_on_signals changes in the process (the two handlers, Python's
    wakeup fd, the unraisable hook) is put back after the test, and the pipe it keeps open is closed then."""

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        self.mod = load_server_module(tmp)
        self.httpd = self.server()

    def server(self):
        httpd = self.mod.BoundedServer(("127.0.0.1", 0), self.mod.Handler)
        self.addCleanup(httpd.server_close)
        return httpd

    def install(self, httpd=None, sigint=signal.default_int_handler):
        """stop_on_signals(httpd), as main() calls it, with SIGINT as a terminal leaves it unless told otherwise."""
        httpd = httpd or self.httpd
        for fd in (httpd._wake_r, httpd._wake_w):   # last of the cleanups: the server itself never closes them
            self.addCleanup(os.close, fd)
        self.addCleanup(setattr, sys, "unraisablehook", sys.unraisablehook)
        for sig in (signal.SIGTERM, signal.SIGINT):
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        self.addCleanup(signal.set_wakeup_fd, -1)
        signal.signal(signal.SIGINT, sigint)
        self.mod.stop_on_signals(httpd)
        return signal.getsignal(signal.SIGTERM)

    def answers(self, httpd=None):
        with socket.create_connection((httpd or self.httpd).server_address, timeout=10) as client:
            client.sendall(b"GET /nothing-here HTTP/1.0\r\n\r\n")
            return client.recv(12)


class ExternalShutdown(InProcess):
    """serve_external (a server database), with the startup and the steps that need a database replaced."""

    def run_it(self, startup=None, **steps):
        self.install()
        seen = {}

        def note(name, then=None):
            def step(*args, **kwargs):
                seen[name] = signal.getsignal(signal.SIGTERM)
                return then(*args, **kwargs) if then else None
            return step

        lock = mock.Mock()
        lock.close.side_effect = note("lock.close")
        patches = {name: note(name) for name in ("stop_notifier", "flush_token_uses_now", "write_state",
                                                 "_export_if_dirty")}
        patches.update({name: note(name, then) for name, then in steps.items()})
        with mock.patch.object(self.mod, "external_startup", startup or (lambda fatal: None)), \
                mock.patch.object(self.mod, "external_settings_summary"), mock.patch.multiple(self.mod, **patches):
            return self.mod.serve_external(self.httpd, lock), seen, lock

    def test_the_signals_are_ignored_before_the_first_shutdown_step(self):
        self.httpd.request_stop()   # the loop returns at once: only the shutdown is under test
        code, seen, lock = self.run_it()
        self.assertIsNone(code)
        self.assertEqual({name: handler is signal.SIG_IGN for name, handler in seen.items()},
                         {"stop_notifier": True, "flush_token_uses_now": True, "lock.close": True})
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        signal.raise_signal(signal.SIGTERM)   # nothing happens

    def test_a_step_that_raises_leaves_the_signals_ignored_and_its_error_as_it_is(self):
        """TKT-349: "database is locked" at a shutdown step once skipped the last statement, which was the one
        that ignored the signals, and the next SIGTERM killed the exiting process. Ignoring them is the first
        step now; the step's own error still ends the process as before."""
        def locked(*args, **kwargs):
            raise RuntimeError("database is locked")

        self.httpd.request_stop()
        with self.assertRaisesRegex(RuntimeError, "database is locked"):
            self.run_it(stop_notifier=locked)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    def test_a_failed_start_keeps_the_signals_for_its_back_off_and_its_exit_code(self):
        """fatal() from the startup thread: the back-off must still end at the first signal, so the signals are
        ignored only after it. The failure's exit code is what serve_external returns."""
        real = self.httpd.backoff

        def backoff(seconds):
            handler = signal.getsignal(signal.SIGTERM)
            self.assertTrue(callable(handler), "ignored before the back-off: a stop would wait it out")
            signal.raise_signal(signal.SIGTERM)
            t0 = time.monotonic()
            real(seconds)
            waited.append(time.monotonic() - t0)

        waited = []
        self.httpd.backoff = backoff
        with mock.patch.object(self.mod, "FAILURE_BACKOFF", 120), mock.patch.object(self.mod, "log"):
            code, seen, lock = self.run_it(startup=lambda fatal: fatal(2, "database refused"))
        self.assertEqual(code, 2)
        self.assertLess(waited[0], 30)
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)
        self.assertTrue(callable(seen["stop_notifier"]))
        self.assertIs(seen["lock.close"], signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)


class StopRequest(InProcess):
    """BoundedServer's side of it."""

    def serve(self, **kwargs):
        thread = threading.Thread(target=self.httpd.serve_forever, kwargs=kwargs, daemon=True)
        thread.start()
        return thread

    def test_a_request_made_before_the_loop_starts_is_kept(self):
        self.httpd.request_stop(signal.SIGTERM)
        thread = self.serve()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)

    def test_a_signal_wakes_the_loop_at_once(self):
        """The byte Python's C-level handler writes to the pipe, not the poll: with a poll of an hour only the
        pipe can end the select. The loop runs in the main thread, as in the server."""
        self.install()
        sent = []

        def send():
            self.assertTrue(self.answers().startswith(b"HTTP/1.0 "))   # the loop is in its select
            sent.append(time.monotonic())
            os.kill(os.getpid(), signal.SIGTERM)

        def rescue():   # so that a failure is a failure and not a run that hangs for an hour
            self.httpd._stop_requested = True
            with socket.socket() as s:
                s.connect_ex(self.httpd.server_address)

        sender, watchdog = threading.Timer(0.2, send), threading.Timer(60, rescue)
        sender.start()
        watchdog.start()
        self.httpd.serve_forever(poll_interval=3600)
        took = time.monotonic() - sent[0]
        watchdog.cancel()
        sender.join(10)
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)
        self.assertLess(took, 30)

    def test_a_byte_without_a_stop_request_does_not_spin_the_loop(self):
        """Any signal with a Python handler writes a byte. Unread, it would make every select return at once."""
        os.write(self.httpd._wake_w, b"\x0f" * 100)
        with mock.patch.object(self.httpd, "service_actions") as rounds:
            thread = self.serve(poll_interval=0.2)
            time.sleep(1)
            self.httpd.shutdown()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(rounds.call_count, 20)

    def test_asking_again_and_again_neither_blocks_nor_raises(self):
        for _ in range(200_000):
            self.httpd.request_stop(signal.SIGTERM)
        thread = self.serve()
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_shutdown_from_another_thread_waits_for_the_loop(self):
        """What the PostgreSQL startup's fatal() does."""
        thread = self.serve()
        self.assertTrue(self.answers().startswith(b"HTTP/1.0 "))
        self.httpd.shutdown()
        self.assertTrue(self.httpd._stopped.is_set())
        thread.join(5)
        self.assertFalse(thread.is_alive())

    def test_no_connection_is_accepted_after_the_request(self):
        with socket.create_connection(self.httpd.server_address, timeout=10) as client:
            self.httpd.request_stop()   # the connection waits in the listen queue; the flag is read first
            with mock.patch.object(self.httpd, "_handle_request_noblock") as accept:
                self.httpd.serve_forever()
            accept.assert_not_called()
            client.close()

    def test_the_back_off_ends_at_a_stop_signal(self):
        t0 = time.monotonic()
        self.httpd.backoff(0.3)
        self.assertGreaterEqual(time.monotonic() - t0, 0.3)
        threading.Timer(0.1, self.httpd.request_stop, args=(signal.SIGTERM,)).start()
        t0 = time.monotonic()
        self.httpd.backoff(60)
        self.assertLess(time.monotonic() - t0, 30)

    def test_a_busy_port_is_still_an_oserror_and_leaves_nothing_open(self):
        """main() reads the OSError for its "cannot listen" line; socketserver calls server_close() on the way."""
        before = set(os.listdir("/dev/fd"))
        with self.assertRaises(OSError):
            self.mod.BoundedServer(self.httpd.server_address, self.mod.Handler)
        self.assertEqual(set(os.listdir("/dev/fd")), before)

    def test_the_accept_loop_and_shutdown_are_ours(self):
        """socketserver's serve_forever knows nothing of the stop flag: a refactor must not go back to it."""
        for name in ("serve_forever", "shutdown", "server_close"):
            self.assertIn(name, vars(self.mod.BoundedServer))

    def test_server_close_twice(self):
        self.httpd.server_close()
        self.httpd.server_close()
        self.httpd.request_stop()   # after the close: still nothing raised

    def accept_one(self, start):
        with mock.patch.object(socketserver.ThreadingMixIn, "process_request", start), \
                socket.create_connection(self.httpd.server_address, timeout=10) as client:
            client.shutdown(socket.SHUT_WR)
            self.httpd.handle_request()

    def test_a_failed_start_of_a_thread_that_ran_gives_the_slot_back_once(self):
        """The exception shape of TKT-348. Whatever raises it, the cap must not put its own ValueError
        ('Semaphore released too many times') in its place, nor lose or invent a slot."""
        seen = []

        def start(server, request, client_address):
            server.process_request_thread(request, client_address)   # the thread ran and freed its slot
            raise RuntimeError("release unlocked lock")

        with mock.patch.object(self.httpd, "handle_error", lambda *a: seen.append(sys.exc_info()[1])):
            for _ in range(self.mod.MAX_CONNECTIONS + 1):
                self.accept_one(start)
        self.assertEqual({(type(e), str(e)) for e in seen}, {(RuntimeError, "release unlocked lock")})
        self.assertEqual(self.httpd.refused, 0)
        self.assertEqual(self.httpd._held, set())
        for _ in range(self.mod.MAX_CONNECTIONS):   # every slot is there, and not one more
            self.assertTrue(self.httpd._slots.acquire(blocking=False))
        self.assertFalse(self.httpd._slots.acquire(blocking=False))


class ThePipe(InProcess):
    """TKT-348's R1: no byte meant for the wake pipe may ever reach another file. After a close the pipe's
    descriptor numbers go to the next files opened, during a shutdown a snapshot or the database, and a write
    there succeeds. So: nothing in Python writes to the pipe, and the pipe that Python's C-level signal handler
    writes to (the server process's) is never closed."""

    def reuse(self, numbers):
        """Open files until the descriptor numbers of a closed pipe belong to them. Returns {number: path}."""
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        taken = {}
        for n in range(64):
            path = os.path.join(folder, f"file-{n}")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT)
            self.addCleanup(os.close, fd)
            if fd in numbers:
                taken[fd] = path
            if len(taken) == len(numbers):
                return taken
        self.fail(f"the numbers {numbers} were not handed out again")

    def test_the_server_does_not_write_to_any_descriptor_itself(self):
        source = (Path(__file__).resolve().parent.parent / "server.py").read_text()
        self.assertNotIn("os.write(", source)
        self.assertEqual(source.count("set_wakeup_fd("), 1)

    def test_the_pipe_of_a_server_that_handles_signals_is_never_closed(self):
        self.install()
        pipe = (self.httpd._wake_r, self.httpd._wake_w)
        identity = [os.fstat(fd).st_ino for fd in pipe]
        self.httpd.server_close()
        self.httpd.server_close()
        self.mod.ignore_stop_signals()
        for fd, inode in zip(pipe, identity):
            status = os.fstat(fd)   # still open, and still the pipe
            self.assertTrue(stat.S_ISFIFO(status.st_mode))
            self.assertEqual(status.st_ino, inode)

    def test_signals_after_the_close_reach_only_the_pipe(self):
        """A second SIGTERM during the shutdown steps of a failed start (the signals are still handled there)."""
        self.install()
        self.httpd.server_close()
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        files = []
        for n in range(8):   # what the shutdown steps would open next
            files.append(os.path.join(folder, f"file-{n}"))
            self.addCleanup(os.close, os.open(files[-1], os.O_WRONLY | os.O_CREAT))
        for _ in range(50):
            signal.raise_signal(signal.SIGTERM)
        self.assertEqual([os.path.getsize(f) for f in files], [0] * len(files))
        self.assertGreater(len(os.read(self.httpd._wake_r, 4096)), 0)   # that is where the bytes went

    def test_a_request_after_the_close_writes_to_no_file(self):
        pipe = {self.httpd._wake_r, self.httpd._wake_w}
        self.httpd.server_close()   # no signal handling here: the pipe is closed
        files = self.reuse(pipe)
        self.httpd.request_stop(signal.SIGTERM)
        self.httpd.request_stop()
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)   # still recorded
        self.assertEqual({fd: os.path.getsize(path) for fd, path in files.items()}, dict.fromkeys(files, 0))

    def test_shutdown_from_a_thread_writes_to_no_file(self):
        """fatal() on a PostgreSQL startup thread calls shutdown() while the main thread goes on to server_close()
        and the shutdown steps: 200 times, and no byte may reach a file that got the pipe's number."""
        with mock.patch.object(self.mod.os, "write", side_effect=AssertionError("the server wrote to a descriptor")):
            for n in range(200):
                httpd = self.mod.BoundedServer(("127.0.0.1", 0), self.mod.Handler)
                stopper = threading.Thread(target=httpd.shutdown, daemon=True)
                if n % 2:
                    stopper.start()
                else:   # shutdown() arrives while the loop is in its select
                    threading.Timer(0.001 * (n % 5), stopper.start).start()
                httpd.serve_forever(poll_interval=0.001)
                httpd.server_close()   # the main thread, at once, as serve_external's finally
                files = [tempfile.mkstemp() for _ in range(2)]
                stopper.join(10)
                sizes = [os.path.getsize(path) for _, path in files]
                for fd, path in files:
                    os.close(fd)
                    os.unlink(path)
                self.assertFalse(stopper.is_alive(), f"round {n}")
                self.assertEqual(sizes, [0, 0], f"round {n}")


class Handlers(InProcess):
    """stop_on_signals: which signals, and a handler that cannot hurt whatever it interrupts, itself included."""

    def test_the_first_signal_is_recorded_and_later_ones_change_nothing(self):
        self.install()
        signal.raise_signal(signal.SIGTERM)   # raises nothing here, whatever this statement is
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)
        signal.raise_signal(signal.SIGTERM)
        signal.raise_signal(signal.SIGINT)
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)
        self.httpd.serve_forever()   # returns at once

    def test_ctrl_c_is_recorded_too(self):
        self.install()
        signal.raise_signal(signal.SIGINT)
        self.assertEqual(self.httpd.stop_signal, signal.SIGINT)
        self.httpd.serve_forever()

    def test_an_ignored_sigint_stays_ignored(self):
        """A background job of a non-interactive shell (`bin/start &` in a script) has SIGINT ignored, so that a
        Ctrl-C meant for the foreground does not stop it."""
        self.install(sigint=signal.SIG_IGN)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_IGN)
        signal.raise_signal(signal.SIGINT)
        self.assertIsNone(self.httpd.stop_signal)

    def test_a_signal_that_arrives_inside_the_handler_does_not_nest_it(self):
        """TKT-349, the failure of Python 3.10 on Linux made certain: the handler wrote the wake-up byte itself,
        and a signal that arrived during that system call ran the handler again on top of itself, and so on
        under a flood, until RecursionError was raised into the shutdown steps. Here every write the server makes
        delivers the next signal, as deep as it will go. The handler must make no such call at all."""
        calls = []
        real = os.write

        def write(fd, data):
            calls.append(fd)
            if len(calls) < 100_000:
                signal.raise_signal(signal.SIGTERM)
                for _ in range(100):   # the handler runs here, on top of the handler that called us
                    pass
            return real(fd, data)

        self.install()
        with mock.patch.object(self.mod.os, "write", write):
            signal.raise_signal(signal.SIGTERM)   # RecursionError here before the fix, on every Python
            signal.raise_signal(signal.SIGINT)
        self.assertEqual(calls, [])
        self.assertEqual(self.httpd.stop_signal, signal.SIGTERM)

    def test_the_handler_only_stores_two_attributes(self):
        """No call, no system call, no lock, no log line, no loop: nothing a signal could interrupt half way and
        nothing that takes time, so that handlers cannot pile up under a flood."""
        handler = self.install()
        code = handler.__code__
        ops = [i.opname for i in dis.get_instructions(code)]
        self.assertEqual([op for op in ops if "CALL" in op or "JUMP_BACKWARD" in op or op in ("FOR_ITER", "RAISE_VARARGS",
                                                                                          "IMPORT_NAME")], [])
        self.assertEqual(set(code.co_names), {"stop_signal", "_stop_requested"})
        self.assertEqual(sum(op == "STORE_ATTR" for op in ops), 2)
        for _ in range(100_000):
            handler(signal.SIGINT, None)
        self.assertEqual(self.httpd.stop_signal, signal.SIGINT)
        self.assertTrue(self.httpd._stop_requested)

    def test_the_server_has_no_handler_that_raises(self):
        source = (Path(__file__).resolve().parent.parent / "server.py").read_text()
        self.assertNotIn("throw(KeyboardInterrupt)", source)
        self.assertEqual(source.count("signal.signal(signal.S"), 2, "a new handler: it must only record")
        self.assertEqual(source.count("signal.signal("), 3)   # those two, and SIG_IGN when the shutdown begins


if __name__ == "__main__":
    unittest.main()
