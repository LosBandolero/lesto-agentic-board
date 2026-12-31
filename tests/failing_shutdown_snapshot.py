"""server.py whose shutdown snapshot fails (TKT-349): `python failing_shutdown_snapshot.py ARMED_FILE`.

It is server.py, run as `__main__` in this process. While ARMED_FILE exists, the snapshot copy raises what a
starved machine once gave at that step: sqlite3.OperationalError('database is locked'). The startup snapshot is
taken before the test arms it.
"""
import os
import runpy
import sqlite3
import sys

ARMED = sys.argv[1]
SERVER = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py")
sys.argv = [SERVER]
sys.path[0] = os.path.dirname(SERVER)

from lesto.storage import durability  # noqa: E402 -- after sys.path names the checkout

_backup = durability.backup


def backup(src_path, tmp):
    if os.path.exists(ARMED):
        raise sqlite3.OperationalError("database is locked")
    return _backup(src_path, tmp)


durability.backup = backup
runpy.run_path(SERVER, run_name="__main__")
