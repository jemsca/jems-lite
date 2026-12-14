"""An exclusive lock on a file, for read-modify-write from several processes.

A tool that keeps a whole table (a JSON file, or a #tables table it reads
and replaces) can be written by the webapp, the operator app's sync, and
scheduled sweeps at the same moment. Each writer takes this lock around
reading the table and writing it back, so a second writer reads the first
one's change instead of overwriting it.

The lock holds between processes on one host, and between hosts only where
they share the lock file's folder on a file system with working locks (a
local disk or a bind mount, not every network share). The lock file is
never removed: removing it while another process waits on it would let two
writers in at once.

#audit keeps its own copy (tools/audit/file_lock.py) for now; it can import
this one when its open pull requests have landed.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

if os.name == "nt":  # pragma: no cover - exercised on Windows hosts only
    import msvcrt

    def _lock(handle) -> None:
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(0.05)

    def _unlock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class FileLock:
    """`with FileLock(path):` holds an exclusive lock on `path`, creating
    the file (and its folder) if needed. Not re-entrant."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._handle = None

    def __enter__(self) -> "FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(self.path, "a+b")
        _lock(self._handle)
        return self

    def __exit__(self, *exc) -> None:
        try:
            _unlock(self._handle)
        finally:
            self._handle.close()
            self._handle = None
