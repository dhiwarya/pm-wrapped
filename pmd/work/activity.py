"""Batch action activity without blocking a model's stdout reader on SQLite."""

import logging
import sqlite3
from contextlib import closing
from threading import Event, Lock, Thread

from ..data import db, work
from .actions.checks import TOKEN
from .decide import CREDENTIAL

LOG = logging.getLogger(__name__)


class Writer:
    def __init__(self, path, action_id):
        self.path, self.action_id = path, action_id
        self.pending = []
        self.lock = Lock()
        self.stop = Event()
        self.thread = Thread(target=self._write, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()

    def add(self, kind, text):
        row = (self.action_id, work.stamp(), kind, text)
        with self.lock:
            self.pending.append(row)

    def _write(self):
        while True:
            finished = self.stop.wait(0.5)
            with self.lock:
                rows, self.pending = self.pending, []
            if rows:
                try:
                    batch = [(action, at, kind, _clean(text)) for action, at, kind, text in rows]
                    with closing(db.connect(self.path)) as conn, db.transaction(conn):
                        conn.executemany("INSERT INTO agent_activity(action_id, at, kind, text) VALUES (?, ?, ?, ?)",
                                         batch)
                except sqlite3.Error:
                    LOG.warning("Could not save activity for agent action %s", self.action_id)
            if finished:
                return


def _clean(text):
    raw = CREDENTIAL.sub(b"[redacted]", text.encode("utf-8", "replace"))
    text = TOKEN.sub(b"[redacted]", raw).decode().replace("\x00", "")
    return text if len(text) <= 8000 else text[:7999] + "…"
