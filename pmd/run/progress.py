"""Persist a run's progress in short transactions, independent of its read connection."""

from collections import defaultdict, deque
from contextlib import closing, contextmanager
from time import monotonic

from ..data import db
from ..data.run import stamp


class Progress:
    def __init__(self, path, run_id, labels=(), *, clock=monotonic):
        self.path = path
        self.run_id = run_id
        self.clock = clock
        self.pending = defaultdict(deque)
        self.order = 0
        self.current = None
        if labels:
            rows = []
            for label in labels:
                self.order += 1
                self.pending[label].append(self.order)
                rows.append((run_id, self.order, label))
            with self._write() as conn:
                conn.executemany("INSERT INTO run_step(run_id, ord, label) VALUES (?, ?, ?)", rows)

    @contextmanager
    def _write(self):
        with closing(db.connect(self.path)) as conn, db.transaction(conn):
            yield conn

    def _update_run(self, conn, at):
        conn.execute(
            "UPDATE run SET progress_step = ?, progress_done = ?, progress_total = ?, progress_at = ? WHERE id = ?",
            (self.label, self.done, self.total, at, self.run_id),
        )

    def step(self, label, total=None):
        self.finish_step()
        pending = self.pending[label]
        at = stamp()
        with self._write() as conn:
            if pending:
                self.current = pending.popleft()
            else:
                self.order += 1
                self.current = self.order
                conn.execute("INSERT INTO run_step(run_id, ord, label) VALUES (?, ?, ?)",
                             (self.run_id, self.current, label))
            self.label, self.done, self.total = label, 0, total
            conn.execute("UPDATE run_step SET state = 'RUNNING', started_at = ?, done = ?, total = ? "
                         "WHERE run_id = ? AND ord = ?", (at, self.done, total, self.run_id, self.current))
            self._update_run(conn, at)
        self.last_write = self.clock()

    def _save(self, state=None):
        at = stamp()
        with self._write() as conn:
            if state is None:
                conn.execute("UPDATE run_step SET done = ?, total = ? WHERE run_id = ? AND ord = ?",
                             (self.done, self.total, self.run_id, self.current))
            else:
                conn.execute("UPDATE run_step SET done = ?, total = ?, state = ?, ended_at = ? "
                             "WHERE run_id = ? AND ord = ?",
                             (self.done, self.total, state, at, self.run_id, self.current))
            self._update_run(conn, at)

    def advance(self, n=1):
        if self.current is None:
            return
        self.done += n
        if self.clock() - self.last_write >= 1:
            self._save()
            self.last_write = self.clock()

    def finish_step(self, state="DONE"):
        if state not in ("DONE", "SKIPPED", "FAILED"):
            raise ValueError(f"Invalid terminal step state: {state}")
        if self.current is not None:
            self._save(state)
            self.current = None

    def reporter(self, prefix=""):
        """Bind a source's progress callback to its step labels."""
        def report(label, done, total):
            label = prefix + label
            if self.current is None or self.label != label:
                self.step(label, total)
            elif self.total != total:
                self.total = total
                self._save()
                self.last_write = self.clock()
            self.advance(done - self.done)

        return report
