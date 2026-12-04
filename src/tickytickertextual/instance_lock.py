"""Cap how many tickytickertextual UI processes may run at once.

Every `tickytickertextual.app` process - whether launched directly via the
`tickytickertextual` CLI or spawned by the browser bridge
(`tickytickertextual-web`, one subprocess per browser connection) - claims one
of `max_instances` numbered slot files under an advisory `flock`. That makes
this the one mechanism shared by both launch paths, so it also doubles as the
source of truth for "how many sessions are active right now".

Kept dependency-free (just `fcntl`/`pathlib`) so the long-lived browser bridge
process can probe it cheaply without importing the rest of the application.
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import TextIO

DEFAULT_MAX_INSTANCES = 3


class InstanceAlreadyRunning(RuntimeError):
    """Raised when every session slot is already claimed."""


class BoundedInstanceLock:
    """Hold one of `max_instances` advisory slot locks for the process lifetime."""

    def __init__(self, path: Path, max_instances: int = DEFAULT_MAX_INSTANCES) -> None:
        self.base_path = path.expanduser()
        self.max_instances = max_instances
        self._handle: TextIO | None = None
        self.slot: int | None = None

    def _slot_path(self, index: int) -> Path:
        return self.base_path.with_name(f"{self.base_path.name}.{index}")

    def acquire(self) -> None:
        self.base_path.parent.mkdir(parents=True, exist_ok=True)
        for index in range(self.max_instances):
            handle = self._slot_path(index).open("a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                handle.close()
                continue
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            self._handle = handle
            self.slot = index
            return
        raise InstanceAlreadyRunning(
            f"All {self.max_instances} tickytickertextual sessions are in use right now. "
            "Please try again once someone disconnects."
        )

    def release(self) -> None:
        handle = self._handle
        if handle is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()
            self._handle = None
            self.slot = None

    def __enter__(self) -> BoundedInstanceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.release()

    def active_count(self) -> int:
        """Probe every slot and count how many are currently claimed (this one included)."""
        count = 0
        for index in range(self.max_instances):
            if self.slot == index:
                count += 1
                continue
            try:
                handle = self._slot_path(index).open("a+")
            except OSError:
                continue
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                count += 1
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        return count


def count_active_instances(path: Path, max_instances: int = DEFAULT_MAX_INSTANCES) -> int:
    """Probe slot occupancy without claiming one, e.g. from the browser bridge."""
    return BoundedInstanceLock(path, max_instances).active_count()
