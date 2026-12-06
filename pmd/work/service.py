"""Poll GitHub for My work and run one queue action at a time."""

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

from ..adapters import links, object_list
from ..adapters.github import branch_pattern_regex, issue_row, pull_rows
from ..data import db, work
from ..run.controller import default_github, tz_of
from ..run.lock import Busy, exclusive
from ..sources.github import GitHubError, GitHubRateLimit, login, owner_issue, owner_pull, read_issue, read_pull, read_token, review_owed
from .loop import WorkCycle, _safe_text, run_tick
from .state import State, pr_state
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


def _with_comments(conn, source_id, kind, number, payload, previous):
    # GitHub returns comment deltas. Use the saved events to seed a read after restart.
    if previous is None:
        previous = {"comments": [], "review_comments": []}
        for event in conn.execute("""
            SELECT e.github_id, e.body, e.url FROM work_event e JOIN work_item w ON w.id = e.work_item_id
            WHERE w.source_id = ? AND w.kind = ? AND w.number = ? AND e.kind IN ('COMMENT', 'REVIEW_COMMENT')
            ORDER BY e.at, e.id
        """, (source_id, kind, number)):
            field, _, comment_id = event["github_id"].partition(":")
            if field in previous and comment_id.isdecimal():
                previous[field].append({"id": int(comment_id), "body": event["body"], "html_url": event["url"]})
        saved = conn.execute("SELECT details FROM work_item WHERE source_id = ? AND kind = ? AND number = ?",
                             (source_id, kind, number)).fetchone()
        if saved:
            previous["deleted_inputs"] = json.loads(saved["details"]).get("deleted_inputs", ())
    combined = {**payload}
    deleted = set(previous.get("deleted_inputs", ())) | set(payload.get("deleted_inputs", ()))
    for field in ("comments", "review_comments"):
        old, new = object_list(previous.get(field)), object_list(payload.get(field))
        if old or new:
            deleted -= {f"{field}:{comment['id']}" for comment in new if comment.get("id")}
            comments = {c.get("id") or c.get("html_url"): c for c in (*old, *new)}
            combined[field] = [c for c in comments.values() if f"{field}:{c.get('id')}" not in deleted]
    for field in ("timeline", "sub_issues"):
        if field not in combined and field in previous:
            combined[field] = previous[field]
    combined["deleted_inputs"] = sorted(deleted)
    return combined


class SourcePoll:
    def __init__(self, client, cache, source, owners):
        self.client, self.cache = client, cache
        self.repo, self.source_id = source["github_repo"], source["id"]
        self.owners = owners
        self.pulls = {}
        self.reviews = {}
        self.issues = {}
        self.tips = {}
        self.fresh = set()
        self.base = {"source_id": self.source_id, "project_id": source["project_id"], "snapshot_id": 0}

    def pull_rows(self, source, entry):
        patterns = branch_pattern_regex(source["branch_unit_pattern"])
        try:
            task_rx = re.compile(source["task_key_pattern"]) if source["task_key_pattern"] else None
        except re.error:
            task_rx = None  # The feed reports the invalid pattern.
        return pull_rows(entry, base=self.base, patterns=patterns, task_rx=task_rx)

    def read(self, conn, source, number, known, at, *, tip=None):
        entry = read_pull(self.client, self.repo, number, owners=self.owners, known=known)
        if not owner_pull(entry["pr"], self.owners):
            self.pulls.pop(number, None)
            return None
        row, reviews = self.pull_rows(source, entry)
        last = self.pulls.get(number)
        combined = _with_comments(conn, self.source_id, "PR", number, entry, last.entry if last else None)
        with db.transaction(conn):
            work.update_item(conn, source, row, entry, "PR", self.owners,
                             sorted(reviews, key=lambda review: review["reviewer_raw"]), work.stamp(at))
        self.fresh.add(number)
        if row["state"] == "OPEN":
            self.pulls[number] = PullRead(combined, at, tip)
        else:
            self.pulls.pop(number, None)
        return combined

    def poll_pulls(self, conn, source, clock, stopped, max_age):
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
                return {}, {}
            self.tips[branch] = self.client.json(f"{prefix}/branches/{quote(branch, safe='')}")["commit"]["sha"]

        # Include unfinished actions on closed PRs so a restart can reconcile them.
        tracked = {row["number"]: row["running"] for row in conn.execute("""
            SELECT number, ? AND EXISTS (SELECT 1 FROM agent_action
                WHERE work_item_id = w.id AND result IS NULL) AS running FROM work_item w
            WHERE source_id = ? AND kind = 'PR' AND lower(author_raw) IN (SELECT value FROM json_each(?))
              AND NOT coalesce(json_extract(details, '$.fork'), 0)
              AND (github_state = 'OPEN' OR running)
        """, (source["mode"] != "OFF", self.source_id, json.dumps(sorted(self.owners))))}
        closing = sorted((tracked.keys() | self.pulls.keys()) - listed.keys())
        cutoff = clock() - max_age
        changed = {}
        observed = {}
        for number, pr in mine.items():
            tip = self.tips.get(_branch(pr, "base", "ref"))
            last = self.pulls.get(number)
            if last and not tracked.get(number) and last.is_current(pr, tip, cutoff):
                observed[number] = last.entry
                item = conn.execute("SELECT * FROM work_item WHERE source_id = ? AND kind = 'PR' AND number = ?",
                                    (self.source_id, number)).fetchone()
                if item:
                    work.refresh_pr_turn(conn, dict(item, project_id=source["project_id"]), at=work.stamp(clock()),
                                         mode=source["mode"])
            else:
                changed[number] = tip
        if changed or closing:
            known = work.poll_records(conn, self.source_id, self.owners, kind="PR")
            for number, tip in [*changed.items(), *((number, None) for number in closing)]:
                if stopped.is_set():
                    return {}, {}
                entry = self.read(conn, source, number, known.get(number), clock(), tip=tip)
                if entry is not None:
                    observed[number] = entry
        return observed, listed

    def poll_reviews(self, conn, source, listed, at):
        owed = {n: pr for n, pr in listed.items() if review_owed(pr, self.owners)}
        tracked = work.poll_records(conn, self.source_id, self.owners, kind="REVIEW_OWED")
        for number in sorted(owed.keys() | tracked.keys()):
            pr = listed.get(number)
            if pr is None:
                pr = self.client.json(f"/repos/{self.repo}/pulls/{number}")
            if number in owed and self.reviews.get(number) == pr:
                continue
            entry = {"pr": pr}
            row, _ = self.pull_rows(source, entry)
            with db.transaction(conn):
                work.update_item(conn, source, row, entry, "REVIEW_OWED", self.owners, [], at)
        self.reviews = owed

    def poll_issues(self, conn, stopped, login_name):
        url = f"/repos/{self.repo}/issues"
        listed = {raw["number"]: raw for raw in self.client.paged(
            url, {"state": "open", "assignee": login_name}, max_pages=None,
        ) if raw.get("state") == "open" and "pull_request" not in raw and owner_issue(raw, self.owners)}
        known = work.poll_records(conn, self.source_id, self.owners, kind="ISSUE")
        observed = {}
        for number in sorted(listed.keys() | known.keys()):
            if stopped.is_set():
                return {}
            last = self.issues.get(number)
            if number not in listed:
                raw = self.client.json(f"{url}/{number}")
            elif last is not None and last.get("updated_at") == listed[number].get("updated_at"):
                observed[number] = (last, last, False)
                continue
            else:
                raw = read_issue(self.client, self.repo, listed[number], known.get(number, {}))
            combined = _with_comments(conn, self.source_id, "ISSUE", number, raw, last)
            observed[number] = (raw, combined, True)
        return observed

    def refresh(self, conn, source, number, clock):
        pr = self.pulls[number].entry["pr"]
        tip = self.tips.get(_branch(pr, "base", "ref"))
        known = work.poll_records(conn, self.source_id, self.owners, kind="PR")
        return self.read(conn, source, number, known.get(number), clock(), tip=tip)


class AgentService:
    def __init__(self, conn, config, github_factory, clock, stopped):
        self.conn, self.config = conn, config
        self.github_factory, self.clock, self.stopped = github_factory, clock, stopped
        self.token = None
        self.identity_pending = True
        self.sources = {}
        self.rate_delay = 0
        self.last_prune = None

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
        return {source["id"]: source for source in self.conn.execute("""
            SELECT s.*, ps.branch_unit_pattern, ps.task_key_pattern, coalesce(a.mode, 'OFF') AS mode
            FROM source s JOIN project p ON p.id = s.project_id
            JOIN project_setting ps ON ps.project_id = p.id LEFT JOIN source_agent a ON a.source_id = s.id
            WHERE s.enabled AND p.state = 'ACTIVE' AND s.github_repo <> ''
            ORDER BY p.id, s.id
        """)}

    def _login(self):
        try:
            token = read_token(self.config.data_dir / "secrets" / "github-token")
            if token != self.token:
                self.close()
                self.token = token
                self.identity_pending = True
            if not token:
                return None
            if self.identity_pending or not work.setting(self.conn, "work_login"):
                with closing(self.github_factory(token, lambda *_: None)) as client:
                    name = login(client.json("/user")).strip()
                if not name:
                    raise GitHubError("GitHub did not return a login for the read token.")
                _status(self.conn, "work_login", name)
                self.identity_pending = False
            return next(iter(work.owner_logins(self.conn)[0]), None)
        except Exception as exc:
            self._problem("GitHub read credentials", exc)
            return None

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

    def _publish_links(self, sources, pulls, listed, issues, at):
        items = {}
        entries = {key: {"pr": pr} for key, pr in listed.items()} | pulls
        for (sid, number), entry in entries.items():
            row, reviews = self.sources[sid].pull_rows(sources[sid], entry)
            items[sid, "PR", number] = {"kind": "PR", "row": row, "payload": entry, "reviews": reviews}
        for (sid, number), (_, combined, _) in issues.items():
            row = issue_row(combined, base=self.sources[sid].base)
            items[sid, "ISSUE", number] = {"kind": "ISSUE", "row": row, "payload": combined}

        projects = {source["project_id"]: source for source in sources.values()}
        found = links.extract(items, sources, projects).rows.get("link", [])
        closing_prs = {}
        for link in found:
            if link["kind"] != "CLOSES":
                continue
            start, target = links.endpoints(link)
            item = items.get(start)
            if target not in items or target[1] != "ISSUE" or not item or item["row"]["state"] != "OPEN":
                continue
            sid, _, number = start
            source, row = sources[sid], item["row"]
            saved = self.conn.execute("SELECT state, turn, details FROM work_item WHERE source_id = ? AND kind = 'PR' "
                                      "AND number = ? AND github_state = 'OPEN'", (sid, number)).fetchone()
            classification = (State(saved["state"], saved["turn"], json.loads(saved["details"]).get("turn_reviewer", ""))
                              if (sid, number) in pulls and saved else pr_state(row, reviews=item["reviews"]))
            closing_prs.setdefault(target, []).append({
                "classification": classification,
                "item": {"source_key": source["key"], "repository": source["github_repo"], "number": number,
                         "title": row["title"], "url": row["src_url"], "state": classification.state},
            })

        keys = {(sid, "PR", number) for sid, number in pulls}
        removed = set()
        with db.transaction(self.conn):
            for (sid, number), (raw, _, fresh) in issues.items():
                key = sid, "ISSUE", number
                poll = self.sources[sid]
                chosen = min(closing_prs.get(key, ()), default=None,
                             key=lambda value: (value["item"]["repository"], value["item"]["number"]))
                work.update_item(self.conn, sources[sid], items[key]["row"], raw, "ISSUE", poll.owners, [], at,
                                 closing_pr=chosen, observed=fresh)
                if raw["state"] == "open" and not owner_issue(raw, poll.owners):
                    removed.add(key)
                else:
                    keys.add(key)
            # Keep evidence from closed items after their final detail read.
            closed = {(row["source_id"], row["kind"], row["number"]) for row in self.conn.execute(
                "SELECT source_id, kind, number FROM work_item WHERE github_state <> 'OPEN' AND kind IN ('PR', 'ISSUE')"
            ) if row["source_id"] in sources}
            work.replace_links(self.conn, keys, found, at, removed=removed, closed_evidence=closed - items.keys())
        for (sid, number), (raw, combined, _) in issues.items():
            poll = self.sources[sid]
            if raw["state"] == "open" and owner_issue(raw, poll.owners):
                poll.issues[number] = combined
            else:
                poll.issues.pop(number, None)

    def cycle(self, *, model, transport, tree_factory):
        stamp = work.stamp(self.clock())
        _status(self.conn, "agent_service_seen_at", stamp)
        _status(self.conn, "agent_service_polled_at", stamp)
        self.rate_delay = 0
        if not (name := self._login()):
            return False

        eligible = self._eligible()
        for sid in self.sources.keys() - eligible.keys():
            self.sources.pop(sid).client.close()
        observed, listed, issues = {}, {}, {}
        max_age = timedelta(minutes=int(work.setting(self.conn, "agent_refresh_minutes", "10")))
        for sid, source in eligible.items():
            if self.stopped.is_set() or self.rate_delay:
                break
            poll = None
            try:
                poll = self._source_poll(source, {name})
                entries, listing = poll.poll_pulls(self.conn, source, self.clock, self.stopped, max_age)
                observed.update({(sid, number): entry for number, entry in entries.items()})
                listed.update({(sid, number): pr for number, pr in listing.items()})
                if not self.stopped.is_set():
                    poll.poll_reviews(self.conn, source, listing, work.stamp(self.clock()))
                    issues.update({(sid, number): item for number, item in
                                   poll.poll_issues(self.conn, self.stopped, name).items()})
            except Exception as exc:  # Continue polling the other sources.
                self._problem(source["github_repo"], exc)
            finally:
                if poll is not None:
                    self._save_cache(poll)
        if self.stopped.is_set():
            return False
        try:
            self._publish_links(eligible, observed, listed, issues, work.stamp(self.clock()))
        except (sqlite3.Error, ValueError) as exc:
            self._problem("My work links and issues", exc)
            return False
        if self.rate_delay:
            return False

        actionable_pulls = {key: entry for key, entry in observed.items() if eligible[key[0]]["mode"] != "OFF"}

        def before_action(item):
            if self.stopped.is_set() or self.rate_delay:
                actionable_pulls.clear()
                return False
            sid, number = item["source_id"], item["number"]
            key = sid, number
            poll = self.sources[sid]
            if number in poll.fresh:
                return True
            source = eligible[sid]
            try:
                entry = poll.refresh(self.conn, source, number, self.clock)
                if entry is not None:
                    observed[key] = actionable_pulls[key] = entry
                else:
                    observed.pop(key, None)
                    actionable_pulls.pop(key, None)
                    listed.pop(key, None)
                self._publish_links(eligible, observed, listed,
                                    {key: (raw, combined, False) for key, (raw, combined, _) in issues.items()},
                                    work.stamp(self.clock()))
            except Exception as exc:
                self._problem(poll.repo, exc)
                actionable_pulls.pop(key, None)
            finally:
                self._save_cache(poll)
            return False

        cycle = WorkCycle(remaining=1)
        now = self.clock().astimezone(tz_of(self.conn))
        prune = self.last_prune != now.date()
        options = dict(now=now, github_factory=self.github_factory, model=model, transport=transport,
                       tree_factory=tree_factory, cycle=cycle, service=True)
        problem = run_tick(self.conn, self.config, None, observed=actionable_pulls, part="PULLS",
                           before_action=before_action, prune=prune, **options)
        if prune and not problem:
            self.last_prune = now.date()
        actionable_issues = {key: raw for key, (raw, _, _) in issues.items() if eligible[key[0]]["mode"] != "OFF"}
        if (not problem and not cycle.rate_limit and not self.rate_delay and not self.stopped.is_set()
                and cycle.remaining and actionable_issues):
            problem = run_tick(self.conn, self.config, None, observed=actionable_issues, part="ISSUES", **options)
            queue = "Issue queue"
        else:
            queue = "PR queue"
        if cycle.rate_limit:
            self._problem("GitHub action read", cycle.rate_limit)
        elif problem and problem != "A work tick is in progress.":
            self._problem(queue, problem)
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
