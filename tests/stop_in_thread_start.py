"""server.py with a stop signal delivered at one exact place: inside Thread.start() of the accept loop (TKT-348).

Run as `python stop_in_thread_start.py SIGNAL ARMED_FILE` with the server's environment. It is server.py, run as
`__main__` in this process, with two methods of `threading` wrapped. While ARMED_FILE exists, the next connection
the accept loop takes gets SIGNAL raised in the main thread at the first statement of Condition._acquire_restore,
under Thread.start() -> self._started.wait(): where a real signal landed in TKT-348. At that point the Event's lock
is not held, so an exception raised there by a signal handler leaves `with self._cond:` in Event.wait as
RuntimeError('release unlocked lock'), on every Python from 3.10 to 3.15 at least; it is only likelier on 3.10,
which runs signal handlers at more places. The new thread waits until the accept loop is inside that wait, so no
timing is involved. ARMED_FILE is removed when the signal has been raised. For SIGINT the server starts with Python's
default handler, as in a terminal, also when this process inherited SIGINT as ignored.
"""
import _thread
import os
import runpy
import signal
import sys
import threading

SIGNAL = getattr(signal, sys.argv[1])
ARMED = sys.argv[2]
SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py")

_waiting = _thread.allocate_lock()   # held until the accept loop is inside Condition.wait under Thread.start()
_waiting.acquire()
_condition_wait = threading.Condition.wait
_acquire_restore = threading.Condition._acquire_restore
_event_set = threading.Event.set


def _called_from(name):
    frame = sys._getframe(2)
    while frame is not None:
        if frame.f_code.co_name == name and frame.f_code.co_filename == threading.__file__:
            return True
        frame = frame.f_back
    return False


def _in_main_thread():
    return _thread.get_ident() == threading.main_thread().ident   # not current_thread(): it can call Event.set


def _accepting():
    return _in_main_thread() and os.path.exists(ARMED) and _called_from("start")


def condition_wait(self, timeout=None):
    if _accepting() and _waiting.locked():
        _waiting.release()   # our waiter is registered before the new thread can take the Event's lock
    return _condition_wait(self, timeout)


def acquire_restore(self, state):
    if _accepting():
        os.unlink(ARMED)
        signal.raise_signal(SIGNAL)
        for _ in range(100):   # the handler runs here, in this frame, before the lock is taken again
            pass
    return _acquire_restore(self, state)


def event_set(self):
    if not _in_main_thread() and os.path.exists(ARMED) and _called_from("_bootstrap_inner"):
        _waiting.acquire(timeout=10)   # the new thread says "started" only once the accept loop waits for it
    return _event_set(self)


if SIGNAL == signal.SIGINT:
    # The Ctrl-C of a terminal, whatever this test run was started as (TKT-349). A run that is a background job
    # of a non-interactive shell (`bin/test --part 3/4 &` in a script), or under nohup, starts with SIGINT ignored
    # and hands that on; the server then rightly keeps it ignored, and there would be nothing to test.
    signal.signal(signal.SIGINT, signal.default_int_handler)
threading.Condition.wait = condition_wait
threading.Condition._acquire_restore = acquire_restore
threading.Event.set = event_set
sys.argv = [SERVER]
sys.path[0] = os.path.dirname(SERVER)
runpy.run_path(SERVER, run_name="__main__")
