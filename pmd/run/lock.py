"""Process locks for feeds, snapshot publication, and onboarding.

An exclusive ``flock`` on a file in the data directory. The kernel releases it when
the process ends, so a crashed run never leaves a stale lock.
"""

from __future__ import annotations

import fcntl
import os
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from ..rules.schedule import FEEDS


class Busy(RuntimeError):
    pass


@contextmanager
def _lock(path: Path, what: str, mode: int, wait: bool):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = open(path, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle.fileno(), mode if wait else mode | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            holder = handle.read().strip() or "another process"
            raise Busy(f"A run or onboarding is in progress ({holder}).") from None
        if mode == fcntl.LOCK_EX:
            handle.seek(0)
            handle.truncate()
            handle.write(f"{what}, pid {os.getpid()}, since {datetime.now(UTC):%Y-%m-%d %H:%M} UTC")
            handle.flush()
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def exclusive(path: Path, what: str, *, wait: bool = False):
    return _lock(path, what, fcntl.LOCK_EX, wait)


def shared(path: Path, what: str):
    """Let ticks overlap while excluding interrupted-tick recovery."""
    return _lock(path, what, fcntl.LOCK_SH, True)


@contextmanager
def exclusive_run_inputs(data_dir: Path, what: str):
    """Guard removal of sources and mirrors against readers from every feed."""
    with ExitStack() as stack:
        stack.enter_context(exclusive(data_dir / "run.lock", what))
        for name in ("baseline", *FEEDS):
            stack.enter_context(exclusive(data_dir / "locks" / f"{name}.lock", what))
        yield
