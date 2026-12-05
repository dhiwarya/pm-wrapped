"""Poll GitHub and run one PR queue action at a time."""

import json
import logging
import re
import signal
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Event, Thread, current_thread, main_thread
from urllib.parse import quote

from ..adapters.github import branch_pattern_regex, pull_rows
from ..data import db, work
from ..run.controller import default_github, tz_of
from ..run.lock import Busy, exclusive
from ..sources.github import GitHubRateLimit, owner_pull, read_pull, read_token
from .loop import WorkCycle, _safe_text, run_tick
from .tree import WorkTree

LOG = logging.getLogger(__name__)


def _utc_now():
    return datetime.now(UTC)


def _status(conn, key, value):
    conn.execute("""
        INSERT INTO setting(key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value WHERE value <> excluded.value
    """, (key, value))


@contextmanager
def _stop_on_signal(stopped):
    previous = {}

    def stop(*_):
        stopped.set()

    if current_thread() is main_thread():
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous[signum] = signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _keep_alive(config, clock, stopped):
    # A slow GitHub read, rate-limit wait or model action can outlast the lease.
    with closing(db.connect(config.db_path)) as conn:
        while not stopped.wait(30):
            try:
                _status(conn, "agent_service_seen_at", work.stamp(clock()))
            except sqlite3.Error as exc:
                LOG.warning("Could not update the agent service heartbeat: %s", exc)


def _branch(pr, side, key):
    return (pr.get(side) or {}).get(key)


def _version(pr):
    return pr.get("updated_at"), _branch(pr, "head", "sha"), _branch(pr, "base", "ref")


@dataclass
class PullRead:
    entry: dict
    at: datetime
    base_tip: str | None

    def is_current(self, listed, tip, cutoff):
        pr = self.entry["pr"]
        return (pr.get("mergeable") is not None and self.at > cutoff
                and self.base_tip == tip and _version(pr) == _version(listed))


class SourcePoll:
    def __init__(self, client, cache, source, owners):
        self.client, self.cache = client, cache
        self.repo, self.source_id = source["github_repo"], source["id"]
        self.owners = owners
        self.pulls = {}
        self.tips = {}
        self.fresh = set()

    def read(self, conn, source, number, known, at, *, tip=None):
        entry = read_pull(self.client, self.repo, number, owners=self.owners, known=known)
        pr = entry["pr"]
        if not owner_pull(pr, self.owners):
            self.pulls.pop(number, None)
            return None
        patterns = branch_pattern_regex(source["branch_unit_pattern"])
        try:
            task_rx = re.compile(source["task_key_pattern"]) if source["task_key_pattern"] else None
        except re.error:
            task_rx = None  # The feed reports the invalid pattern.
        base = {"source_id": self.source_id, "project_id": source["project_id"], "snapshot_id": 0}
        row, reviews = pull_rows(entry, base=base, patterns=patterns, task_rx=task_rx)
        with db.transaction(conn):
            work.update_item(conn, source, row, entry, "PR", self.owners,
                             sorted(reviews, key=lambda review: review["reviewer_raw"]), work.stamp(at))
        self.fresh.add(number)
        if row["state"] == "OPEN":
            self.pulls[number] = PullRead(entry, at, tip)
        else:
            self.pulls.pop(number, None)
        return entry

    def poll(self, conn, source, clock, stopped, max_age):
        self.fresh.clear()
        prefix = f"/repos/{self.repo}"
        listed = {pr["number"]: pr for pr in self.client.paged(
            f"{prefix}/pulls", {"state": "open", "sort": "updated", "direction": "desc"}, max_pages=None,
        )}
        mine = {number: pr for number, pr in listed.items() if owner_pull(pr, self.owners)}
        for number in listed.keys() - mine.keys():
            self.pulls.pop(number, None)
        bases = {_branch(pr, "base", "ref") for pr in mine.values()}
        self.tips = {}
        for branch in sorted(bases - {None, ""}):
            if stopped.is_set():
                return {}
            self.tips[branch] = self.client.json(f"{prefix}/branches/{quote(branch, safe='')}")["commit"]["sha"]

        # The feed may have observed a PR that closed before this process started.
        # Include unfinished actions on closed PRs so a restart can reconcile them.
        tracked = {row["number"]: row["running"] for row in conn.execute("""
            SELECT number, EXISTS (SELECT 1 FROM agent_action
                WHERE work_item_id = w.id AND result IS NULL) AS running FROM work_item w
            WHERE source_id = ? AND kind = 'PR' AND lower(author_raw) IN (SELECT value FROM json_each(?))
              AND NOT coalesce(json_extract(details, '$.fork'), 0)
              AND (github_state = 'OPEN' OR running)
        """, (self.source_id, json.dumps(sorted(self.owners))))}
        closing = sorted((tracked.keys() | self.pulls.keys()) - listed.keys())
        cutoff = clock() - max_age
        changed = {}
        observed = {}
        for number, pr in mine.items():
            tip = self.tips.get(_branch(pr, "base", "ref"))
            last = self.pulls.get(number)
            if last and not tracked.get(number) and last.is_current(pr, tip, cutoff):
                observed[number] = last.entry
            else:
                changed[number] = tip
        if changed or closing:
            known = work.poll_records(conn, self.source_id, self.owners)["PULLS"]
            for number, tip in [*changed.items(), *((number, None) for number in closing)]:
                if stopped.is_set():
                    return {}
                entry = self.read(conn, source, number, known.get(number), clock(), tip=tip)
                if entry is not None:
                    observed[number] = entry
        return observed

    def refresh(self, conn, source, number, clock):
        pr = self.pulls[number].entry["pr"]
        tip = self.tips.get(_branch(pr, "base", "ref"))
        known = work.poll_records(conn, self.source_id, self.owners)["PULLS"]
        return self.read(conn, source, number, known.get(number), clock(), tip=tip)


class AgentService:
    def __init__(self, conn, config, github_factory, clock, stopped):
        self.conn, self.config = conn, config
        self.github_factory, self.clock, self.stopped = github_factory, clock, stopped
        self.token = None
        self.sources = {}
        self.rate_delay = 0

    def close(self):
        for poll in self.sources.values():
            poll.client.close()
        self.sources.clear()

    def _problem(self, label, error):
        message = f"{label}: {_safe_text(error)}"
        LOG.warning("%s", message)
        _status(self.conn, "agent_service_error", message)
        if isinstance(error, GitHubRateLimit):
            self.rate_delay = error.delay(self.clock())
        elif str(error) == "GitHub rate limit reached":
            self.rate_delay = 60

    def _eligible(self):
        owner_logins = {}
        eligible = {}
        for source in self.conn.execute("""
            SELECT s.*, ps.branch_unit_pattern, ps.task_key_pattern
            FROM source s JOIN project p ON p.id = s.project_id
            JOIN project_setting ps ON ps.project_id = p.id JOIN source_agent a ON a.source_id = s.id
            WHERE s.enabled AND p.state = 'ACTIVE' AND s.github_repo <> '' AND a.mode IN ('ASK', 'AUTO')
            ORDER BY p.id, s.id
        """):
            project_id = source["project_id"]
            if project_id not in owner_logins:
                owner_logins[project_id] = work.owner_logins(self.conn, project_id)[0]
            if owners := owner_logins[project_id]:
                eligible[source["id"]] = source, owners
        return eligible

    def _source_poll(self, source, owners):
        sid, repo = source["id"], source["github_repo"]
        poll = self.sources.get(sid)
        if poll is None or (poll.repo, poll.owners) != (repo, owners):
            if poll is not None:
                self.sources.pop(sid).client.close()
            cache = self.config.data_dir / "github-cache" / "agent" / f"{sid}.json"
            client = self.github_factory(self.token, lambda *_: None)
            try:
                client.load_cache(cache, keep=True)
            except Exception:
                client.close()
                raise
            poll = self.sources[sid] = SourcePoll(client, cache, source, owners)
        return poll

    def _save_cache(self, poll):
        try:
            poll.client.save_cache(poll.cache)
        except OSError as exc:
            self._problem(poll.repo, exc)

    def cycle(self, *, model, transport, tree_factory):
        stamp = work.stamp(self.clock())
        _status(self.conn, "agent_service_seen_at", stamp)
        _status(self.conn, "agent_service_polled_at", stamp)
        self.rate_delay = 0
        try:
            token = read_token(self.config.data_dir / "secrets" / "github-token")
        except OSError as exc:
            self._problem("GitHub read credentials", exc)
            token = None
        if token != self.token:
            self.close()
            self.token = token
        if not token:
            return False

        eligible = self._eligible()
        for sid in self.sources.keys() - eligible.keys():
            self.sources.pop(sid).client.close()
        observed = {}
        max_age = timedelta(minutes=int(work.setting(self.conn, "agent_refresh_minutes", "10")))
        for sid, (source, owners) in eligible.items():
            if self.stopped.is_set() or self.rate_delay:
                break
            poll = None
            try:
                poll = self._source_poll(source, owners)
                entries = poll.poll(self.conn, source, self.clock, self.stopped, max_age)
                observed.update({(sid, number): entry for number, entry in entries.items()})
            except Exception as exc:  # Continue polling the other sources.
                self._problem(source["github_repo"], exc)
            finally:
                if poll is not None:
                    self._save_cache(poll)
        if self.stopped.is_set() or self.rate_delay or not observed:
            return False

        def before_action(item):
            if self.stopped.is_set() or self.rate_delay:
                observed.clear()
                return False
            sid, number = item["source_id"], item["number"]
            poll = self.sources[sid]
            if number in poll.fresh:
                return True
            source, _ = eligible[sid]
            try:
                entry = poll.refresh(self.conn, source, number, self.clock)
                if entry is not None:
                    observed[sid, number] = entry
                else:
                    observed.pop((sid, number), None)
            except Exception as exc:
                self._problem(poll.repo, exc)
                observed.pop((sid, number), None)
            finally:
                self._save_cache(poll)
            return False

        cycle = WorkCycle(remaining=1)
        problem = run_tick(self.conn, self.config, None, now=self.clock().astimezone(tz_of(self.conn)),
                           observed=observed, github_factory=self.github_factory, model=model, transport=transport,
                           tree_factory=tree_factory, part="PULLS", cycle=cycle, service=True, before_action=before_action)
        if cycle.rate_limit:
            self._problem("GitHub action read", cycle.rate_limit)
        elif problem and problem != "A work tick is in progress.":
            self._problem("PR queue", problem)
        return cycle.remaining == 0


def run_service(config, *, once=False, github_factory=default_github, model=None, transport=None,
                tree_factory=WorkTree, clock=_utc_now, sleep=None):
    """Run until signalled, or perform one poll and up to one action."""
    stopped = Event()
    wait = sleep if sleep is not None else stopped.wait
    try:
        with exclusive(config.data_dir / "locks" / "agent.lock", "agent service"):
            with closing(db.open_store(config.db_path)) as conn, _stop_on_signal(stopped):
                service = AgentService(conn, config, github_factory, clock, stopped)
                heartbeat = None
                if not once:
                    heartbeat = Thread(target=_keep_alive, args=(config, clock, stopped), daemon=True)
                    heartbeat.start()
                try:
                    while not stopped.is_set():
                        acted = service.cycle(model=model, transport=transport, tree_factory=tree_factory)
                        if once or stopped.is_set():
                            break
                        if service.rate_delay:
                            wait(service.rate_delay)
                        elif not acted:
                            wait(int(work.setting(conn, "agent_poll_seconds", "10")))
                finally:
                    stopped.set()
                    if heartbeat is not None:
                        heartbeat.join()
                    service.close()
                    conn.execute("DELETE FROM setting WHERE key = 'agent_service_seen_at'")
    except Busy as exc:
        LOG.warning("%s", exc)
        return 1
    return 0
