"""Fetch, assess and publish the baseline or a single feed (Part 3 §10)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..adapters import Result, aidlc, github as gh_adapter, links as link_adapter, object_list, wbs
from ..config import Config
from ..data import db, retention, run as R, work as W
from ..data.views import local_day_bounds, prose_limit_reached
from ..model import provider
from ..rules import compare, schedule
from ..rules.workdays import working_days_between
from ..sources import git
from ..sources.github import ISSUE_STEPS, PULL_STEPS, GitHubError, ReadOnlyGitHub, fetch_issues, fetch_pulls, fetch_repo, read_token
from ..work import state as work_state
from . import assessment, digest
from .lock import Busy, exclusive, shared
from .progress import Progress

GitHubFactory = Callable[[str | None, Callable], ReadOnlyGitHub]
SOURCE_PARTS = ("DOCS", "PULLS", "ISSUES")
TABLE_PARTS = {
    "unit_state": "DOCS", "unit_stage_state": "DOCS", "task_state": "DOCS",
    "pr_state": "PULLS", "review_state": "PULLS", "issue_state": "ISSUES",
}
HEALTH_REFRESH = ("BASELINE", "PULLS", "ISSUES", "DOCS", "PROSE", "HEALTH")
LINK_REFRESH = ("BASELINE", "PULLS", "ISSUES", "PROSE")
PR_LINKS = {"PR", "PR_SEARCH"}
DOC_LINKS = {"TASK", "TASK_PREFIX", "UNIT"}
DOC_STEPS = ("Fetching repositories", "Reading documents and WBS")
MODEL_STEP = "Reading with the model"
HEALTH_STEP = "Assessing gate health"


@dataclass
class Outcome:
    run_id: int | None
    result: str
    message: str = ""
    snapshot_id: int | None = None
    problems: list[str] = field(default_factory=list)


@dataclass
class SourceRead:
    rows: Result = field(default_factory=Result)
    read: bool = False
    unread: bool = False
    unchanged: set[str] = field(default_factory=set)
    commit: str = ""
    commit_date: str = ""
    mapping: str = ""
    dashboard_updated: str = ""
    objects: dict[int, dict] = field(default_factory=dict)


def tz_of(conn: sqlite3.Connection):
    name = R.setting(conn, "time_zone")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return None  # host local time


def default_github(token: str | None, log: Callable) -> ReadOnlyGitHub:
    return ReadOnlyGitHub(token, log=log)


def run(config: Config, *, trigger: str = "HAND", project_key: str | None = None, baseline: bool = True,
        source_key: str | None = None, now: datetime | None = None,
        github_factory: GitHubFactory = default_github, model_call=None) -> Outcome:
    """The compatibility entry point always reads a full baseline."""
    return _execute(config, "BASELINE", trigger, project_key, source_key, now, github_factory, model_call)


def feed(config: Config, name: str, *, trigger: str, project_key: str | None = None,
         now: datetime | None = None, github_factory: GitHubFactory = default_github, model_call=None) -> Outcome:
    if name not in schedule.FEEDS:
        return Outcome(None, "REFUSED", f"unknown feed {name}")
    with closing(db.open_store(config.db_path)) as conn:
        _recover_interrupted_runs(conn, config, now)
    return _execute(config, name.upper(), trigger, project_key, None, now, github_factory, model_call)


def _due(conn, name, now, tz):
    local_now = now.astimezone(tz)
    bounds = local_day_bounds(local_now.date(), tz)
    options = schedule.settings(name.lower(), lambda key, default: R.setting(conn, key, default))
    completed = conn.execute("SELECT started_at, id FROM run WHERE feed = ? AND scope = '' "
                             "AND result IN ('OK', 'PARTIAL') ORDER BY started_at DESC, id DESC LIMIT 1",
                             (name,)).fetchone()
    failed = conn.execute("""
        WITH latest AS (
            SELECT started_at, id FROM run WHERE feed = ? AND result IN ('OK', 'PARTIAL')
            ORDER BY started_at DESC, id DESC LIMIT 1
        )
        SELECT coalesce(ended_at, started_at) AS failed_at,
               sum(started_at >= ? AND started_at < ?) OVER () AS failed_today
        FROM run WHERE feed = ? AND result = 'FAILED'
          AND NOT EXISTS (SELECT 1 FROM latest WHERE (latest.started_at, latest.id) >= (run.started_at, run.id))
        ORDER BY started_at DESC, id DESC LIMIT 1
    """, (name, *bounds, name)).fetchone()
    last_failed = datetime.fromisoformat(failed["failed_at"]) if failed else None
    failed_today = failed["failed_today"] if failed else 0
    at_limit = name == "PROSE" and prose_limit_reached(
        conn, *bounds, R.setting(conn, "prose_daily_budget_usd", schedule.PROSE_DAILY_BUDGET),
    )
    return schedule.due(local_now, datetime.fromisoformat(completed["started_at"]) if completed else None,
                        options, last_failed=last_failed, failed_today=failed_today, daily_limit_reached=at_limit)


def _fail_interrupted_runs(conn, name, now):
    conn.execute("UPDATE run SET result = 'FAILED', error = 'The previous process ended before publication', "
                 "ended_at = ? WHERE feed = ? AND result = 'RUNNING'", (R.stamp(now), name))


def _recover_interrupted_runs(conn, config, now):
    names = conn.execute("SELECT DISTINCT feed FROM run WHERE result = 'RUNNING'").fetchall()
    for (name,) in names:
        try:
            with exclusive(config.data_dir / "locks" / f"{name.lower()}.lock", name.lower()):
                _fail_interrupted_runs(conn, name, now)
        except Busy:
            continue


def tick(config: Config, *, trigger: str, now: datetime | None = None,
         github_factory: GitHubFactory = default_github, model_call=None):
    """Yield one result at a time so the caller can report it before the next read."""
    from ..work.loop import WorkCycle

    work_cycle = WorkCycle()
    scheduled = trigger.upper() == "SCHEDULE"
    with closing(db.open_store(config.db_path)) as conn:
        _recover_interrupted_runs(conn, config, now)
        if not R.projects(conn):
            yield "", Outcome(None, "SKIPPED", "no project is active")
            return
        tz = tz_of(conn)
        run_id = None
        results = set()
        result = "FAILED"
        with shared(config.data_dir / "locks" / "tick.lock", "tick"):
            try:
                for name in schedule.FEEDS:
                    moment = now or datetime.now(UTC)
                    if scheduled and not _due(conn, name.upper(), moment, tz):
                        continue
                    if not scheduled and name not in ("pulls", "issues"):
                        continue
                    if run_id is None:
                        run_id = R.start_run(conn, trigger.upper(), "", False, moment, feed="TICK")
                        labels = () if scheduled else (schedule.FEED_LABELS["pulls"], schedule.FEED_LABELS["issues"])
                        progress = Progress(config.db_path, run_id, labels)
                    progress.step(schedule.FEED_LABELS[name])
                    try:
                        outcome = _execute(config, name.upper(), trigger, None, None, moment, github_factory,
                                           model_call, check_due=scheduled, work_cycle=work_cycle, parent_run_id=run_id)
                    except Exception as exc:  # the rest of the due feeds still run
                        outcome = Outcome(None, "FAILED", f"{type(exc).__name__}: {exc}")
                    if outcome.result == "REFUSED" and outcome.message.startswith("A run or onboarding is in progress"):
                        outcome = Outcome(None, "SKIPPED", outcome.message)
                    results.add(outcome.result)
                    progress.finish_step({"OK": "DONE", "SKIPPED": "SKIPPED"}.get(outcome.result, "FAILED"))
                    yield name, outcome
                if "PARTIAL" in results or "OK" in results and "FAILED" in results:
                    result = "PARTIAL"
                elif results & {"FAILED", "REFUSED"}:
                    result = "FAILED"
                else:
                    result = "OK" if "OK" in results else "SKIPPED"
            finally:
                if run_id is not None:
                    R.end_run(conn, run_id, result)


def _execute(config, name, trigger, project_key, source_key, now, github_factory, model_call, *, check_due=False,
             work_cycle=None, parent_run_id=None):
    now = now or datetime.now(UTC)
    try:
        with exclusive(config.data_dir / "locks" / f"{name.lower()}.lock", name.lower()):
            with closing(db.open_store(config.db_path)) as conn:
                _fail_interrupted_runs(conn, name, now)
                if check_due and not _due(conn, name, now, tz_of(conn)):
                    return Outcome(None, "SKIPPED", "the feed is no longer due")
                return _run(conn, config, name, trigger.upper(), project_key, source_key, now,
                            github_factory, model_call or provider.call, work_cycle=work_cycle, parent_run_id=parent_run_id)
    except Busy as exc:
        return Outcome(None, "REFUSED", str(exc))


def _run(conn, config, name, trigger, project_key, source_key, now, github_factory, model_call, *,
         work_cycle=None, parent_run_id=None):
    started = monotonic()
    tz = tz_of(conn)
    local_now = now.astimezone(tz)
    day = local_now.date()
    if trigger == "SCHEDULE" and name in ("HEALTH", "DIGEST"):
        if day.weekday() >= 5:
            return Outcome(None, "SKIPPED", f"{day:%A}: no scheduled {name.lower()} feed at the weekend")
        if R.scheduled_run_published_on(conn, name, *local_day_bounds(day, tz), project_key or ""):
            return Outcome(None, "SKIPPED", f"{name.lower()} already published a snapshot today")
    if trigger == "SCHEDULE" and name == "DIGEST":
        existing = conn.execute(
            "SELECT r.scope FROM digest d LEFT JOIN snapshot s ON s.id = d.snapshot_id "
            "LEFT JOIN run r ON r.id = s.run_id WHERE d.day = ?", (day.isoformat(),),
        ).fetchone()
        # A scoped digest leaves the all-project changes refresh due.
        if existing and (not existing["scope"] or existing["scope"] == project_key):
            return Outcome(None, "SKIPPED", "a digest already exists for today")

    projects = R.projects(conn, project_key)
    if not projects:
        return Outcome(None, "REFUSED" if project_key else "SKIPPED",
                       f"no active project {project_key}" if project_key else "no project is active")
    sources = {p["id"]: {s["id"]: s for s in R.sources(conn, p["id"])} for p in projects}
    if source_key and not any(s["key"] == source_key for group in sources.values() for s in group.values()):
        return Outcome(None, "REFUSED", f"no enabled source {source_key} in project {project_key}")

    old = R.current_snapshot(conn)
    previous = old["id"] if old else None
    checkpoints = _checkpoints(conn, previous)
    run_id = R.start_run(conn, trigger, project_key or "", name == "BASELINE", now, feed=name, parent_run_id=parent_run_id)
    work = config.data_dir / "runs" / str(run_id)
    problems = []
    published = False
    progress = None
    try:
        progress = Progress(config.db_path, run_id, _progress_labels(name, projects, sources, source_key))
        fetched = _fetch(conn, config, run_id, name, projects, sources, source_key, checkpoints, work, now,
                         github_factory, problems, progress)
        for (sid, _), read in fetched.items():
            for problem in read.rows.problems:
                pid = next(pid for pid, group in sources.items() if sid in group)
                R.add_problem(conn, run_id=run_id, project_id=pid, stage="ST-2", adapter=problem.adapter,
                              path=problem.path, line=problem.line, reason=problem.reason)
        if fetched and not any(read.read for read in fetched.values()) and (name == "BASELINE" or old is None):
            R.end_run(conn, run_id, "FAILED", "no source could be read: " + "; ".join(problems))
            return Outcome(run_id, "FAILED", "no source could be read", problems=problems)
        prose, judgments = {}, {}
        if name == "HEALTH":
            progress.step(HEALTH_STEP)
        if name in ("BASELINE", "PROSE", "HEALTH") and any(p["prose_reading"] and sources[p["id"]] for p in projects):
            prose, judgments = _assess(conn, config, run_id, name, projects, sources, source_key,
                                       fetched, now, local_now, work, model_call, problems, progress)
        progress.finish_step("FAILED" if name == "HEALTH" and problems else "DONE")
        if name == "DIGEST":
            progress.step("Preparing digest")

        # Read the base only after taking the lock. The entire published snapshot and run status commit together.
        with exclusive(config.data_dir / "locks" / "snapshot.lock", "snapshot publication", wait=True):
            progress.step("Publishing")
            with db.transaction(conn):
                current = R.current_snapshot(conn)
                prior = current["id"] if current else None
                snapshot_time = max(now, datetime.fromisoformat(current["created_at"])) if current else now
                snap = R.new_snapshot(conn, run_id, snapshot_time)
                _merge(conn, prior, snap, run_id, name, projects, sources, source_key, fetched, prose, local_now,
                       publish_work=True)
                if name in HEALTH_REFRESH:
                    _publish_health(conn, prior, snap, projects, local_now, judgments, preserve=name not in ("BASELINE", "HEALTH"))
                digest_text = _write_changes(conn, run_id, name, snap, current, projects, now, local_now)
                result = "PARTIAL" if problems else "OK"
                R.publish(conn, snap)
                R.end_run(conn, run_id, result, **R.model_totals(conn, run_id))
        published = True
        if name in ("PULLS", "ISSUES"):
            from ..work.loop import run_tick

            observed = {(sid, number): payload for (sid, part), read in fetched.items() if part == name and read.read
                        for number, payload in read.objects.items()}
            if problem := run_tick(conn, config, run_id, now=local_now, observed=observed, github_factory=github_factory,
                                   part=name, cycle=work_cycle, service_now=now + timedelta(seconds=monotonic() - started)):
                problems.append(problem)
        if digest_text is not None:
            _write_digest_file(conn, config, run_id, day, digest_text)
        return Outcome(run_id, result, snapshot_id=snap, problems=problems)
    except Exception as exc:  # a run that dies still shows on Runs
        if not published:
            if progress is not None:
                progress.finish_step("FAILED")
            R.end_run(conn, run_id, "FAILED", f"{exc.__class__.__name__}: {exc}", **R.model_totals(conn, run_id))
            return Outcome(run_id, "FAILED", f"{type(exc).__name__}: {exc}", problems=problems)
        raise
    finally:
        try:
            if published:
                retention.prune_snapshots(conn, local_now, int(R.setting(conn, "snapshot_days", str(retention.SNAPSHOT_DAYS))))
            retention.prune_work(config.data_dir / "runs", now, int(R.setting(conn, "work_days", str(retention.WORK_DAYS))))
        except (OSError, sqlite3.Error, ValueError) as exc:
            problems.append("Could not finish retention cleanup")
            R.add_problem(conn, run_id=run_id, stage="ST-8", adapter="retention", reason=str(exc))


def _checkpoints(conn, snapshot):
    return {(r["source_id"], r["part"]): r for r in R.snapshot_rows(conn, "source_checkpoint", snapshot)}


def _source_problem(conn, run_id, p, source, adapter, reason, problems, *, stage="ST-1"):
    text = f"{source['key']}: {reason}"
    problems.append(f"{p['key']}/{text}")
    R.add_problem(conn, run_id=run_id, project_id=p["id"], stage=stage, adapter=adapter, reason=text)


def _show_source(name, sources):
    return name == "BASELINE" or sum(bool(s["github_repo"]) for group in sources.values() for s in group.values()) > 1


def _progress_labels(name, projects, sources, source_key):
    labels = list(DOC_STEPS) if name == "DOCS" else []
    show_source = _show_source(name, sources)
    for p in projects:
        for s in sources[p["id"]].values():
            if source_key and s["key"] != source_key:
                continue
            steps = list(DOC_STEPS) if name == "BASELINE" else []
            if s["github_repo"]:
                if name in ("BASELINE", "PULLS"):
                    steps.extend(PULL_STEPS)
                if name in ("BASELINE", "ISSUES"):
                    steps.extend(ISSUE_STEPS)
            if steps:
                prefix = f"{p['key']} / {s['key']} · " if show_source else ""
                labels.extend(prefix + step for step in steps)
    eligible = [p for p in projects if p["prose_reading"] and sources[p["id"]]]
    if name in ("BASELINE", "PROSE"):
        for p in eligible:
            prefix = f"{p['key']} · " if name == "BASELINE" or len(eligible) > 1 else ""
            labels.append(prefix + MODEL_STEP)
            if name == "BASELINE":
                labels.append(prefix + HEALTH_STEP)
    if name == "HEALTH":
        labels.append(HEALTH_STEP)
    if name == "DIGEST":
        labels.append("Preparing digest")
    return [*labels, "Publishing"]


def _fetch(conn, config, run_id, name, projects, sources, source_key, checkpoints, work, now, github_factory, problems, progress):
    parts = SOURCE_PARTS if name == "BASELINE" else (name,) if name in SOURCE_PARTS else ()
    if not parts:
        return {}
    credentials = config.data_dir / "secrets" / "github-token"
    if name == "DOCS":
        return _fetch_documents(conn, config, run_id, projects, sources, checkpoints, work, credentials, problems, progress)
    token = read_token(credentials) if {"PULLS", "ISSUES"} & set(parts) else None
    fetched = {}
    show_source = _show_source(name, sources)

    def log_request(method, host, path, status):
        R.log_request(conn, run_id=run_id, onboarding_id=None, method=method, host=host, path=path, status=status)
        if owners:
            W.log_request(conn, tick_id=run_id, method=method, host=host, path=path, status=status, at=R.stamp())

    for p in projects:
        owners, _ = W.owner_logins(conn, p["id"])
        for s in sources[p["id"]].values():
            if source_key and s["key"] != source_key:
                continue
            sid = s["id"]
            def problem(adapter, reason):
                _source_problem(conn, run_id, p, s, adapter, reason, problems)

            prefix = f"{p['key']} / {s['key']} · " if show_source else ""
            if "DOCS" in parts:
                mirror = config.data_dir / "mirrors" / f"{sid}.git"
                progress.step(prefix + DOC_STEPS[0], 1)
                read = _fetch_repository(conn, run_id, s, mirror, credentials, problem)
                progress.advance()
                progress.finish_step("DONE" if read.commit else "FAILED")
                if read.commit:
                    progress.step(prefix + DOC_STEPS[1])
                    read = _fetch_docs(conn, run_id, name, p, s, checkpoints.get((sid, "DOCS")), work, mirror, read, problem)
                    progress.finish_step("DONE" if read.read else "FAILED")
                fetched[sid, "DOCS"] = read
            github_parts = [part for part in parts if part != "DOCS" and s["github_repo"]]
            if not github_parts:
                continue
            folder = work / "github" / str(p["id"]) / s["key"]
            for part in github_parts:
                fetched[sid, part] = SourceRead()
            try:
                listing = (PULL_STEPS if "PULLS" in github_parts else ISSUE_STEPS)[0]
                progress.step(prefix + listing)
                if not token:
                    raise GitHubError("no GitHub token, so PRs, reviews and issues were not read")
                cache = config.data_dir / "github-cache" / name.lower() / f"{sid}.json"
                with closing(github_factory(token, log_request)) as client:
                    client.load_cache(cache)
                    old = checkpoints.get((sid, name))
                    read_at = old["read_at"] if old else ""
                    if not read_at and name != "BASELINE":
                        legacy = conn.execute(
                            "SELECT r.started_at FROM run r JOIN run_source rs ON rs.run_id = r.id "
                            "WHERE r.feed = 'BASELINE' AND r.result IN ('OK', 'PARTIAL') AND rs.source_id = ? AND rs.github_read "
                            "ORDER BY r.id DESC LIMIT 1", (sid,),
                        ).fetchone()
                        read_at = legacy[0] if legacy else ""
                    since = datetime.fromisoformat(read_at) if read_at else None
                    fetch = {"BASELINE": fetch_repo, "PULLS": fetch_pulls, "ISSUES": fetch_issues}[name]
                    known = W.poll_records(conn, sid, owners)
                    counts = fetch(client, s["github_repo"], folder, since=since, now=now, owners=owners,
                                   known_work=known if name == "BASELINE" else known[name],
                                   progress=progress.reporter(prefix))
                    client.save_cache(cache)
                parsed = gh_adapter.extract(folder, source_id=sid, project_id=p["id"], snapshot_id=0,
                                            branch_pattern=p["branch_unit_pattern"], task_key_pattern=p["task_key_pattern"])
                for part in github_parts:
                    read = fetched[sid, part]
                    read.read = True
                    payloads = json.loads((folder / f"{part.lower()}.json").read_text(encoding="utf-8"))
                    read.objects = {(payload["pr"] if part == "PULLS" else payload)["number"]: payload for payload in payloads}
                    read.rows.rows = {t: rows for t, rows in parsed.rows.items() if TABLE_PARTS[t] == part}
                fetched[sid, github_parts[0]].rows.problems = parsed.problems
                if counts.get("unread_checks"):
                    fetched[sid, "PULLS"].unread = True
                    problem("github", f"GitHub denied access to CI checks or commit statuses on {counts['unread_checks']} PR(s)")
                if name != "BASELINE" or not fetched[sid, "DOCS"].read:
                    R.add_source_read(conn, run_id=run_id, source_id=sid, branch="", ok=True)
                R.mark_github_read(conn, run_id, sid)
                progress.finish_step()
            except (GitHubError, OSError, ValueError) as exc:
                progress.finish_step("FAILED")
                for part in github_parts:
                    fetched[sid, part] = SourceRead(unread=True)
                if name != "BASELINE":
                    R.add_source_read(conn, run_id=run_id, source_id=sid, branch="", ok=False, error=str(exc))
                problem("github", str(exc))
    return fetched


def _fetch_documents(conn, config, run_id, projects, sources, checkpoints, work, credentials, problems, progress):
    selected = [(p, s, config.data_dir / "mirrors" / f"{s['id']}.git")
                for p in projects for s in sources[p["id"]].values()]
    fetched = {}

    def problem(adapter, reason):
        _source_problem(conn, run_id, p, s, adapter, reason, problems)

    progress.step(DOC_STEPS[0], len(selected))
    for p, s, mirror in selected:
        fetched[s["id"], "DOCS"] = _fetch_repository(conn, run_id, s, mirror, credentials, problem)
        progress.advance()
    readable = [(p, s, mirror) for p, s, mirror in selected if fetched[s["id"], "DOCS"].commit]
    progress.finish_step("DONE" if len(readable) == len(selected) else "FAILED")
    progress.step(DOC_STEPS[1], len(readable))
    failed = False
    for p, s, mirror in readable:
        key = s["id"], "DOCS"
        fetched[key] = _fetch_docs(conn, run_id, "DOCS", p, s, checkpoints.get(key), work, mirror, fetched[key], problem)
        failed |= not fetched[key].read
        progress.advance()
    progress.finish_step("FAILED" if failed else "DONE")
    return fetched


def _fetch_repository(conn, run_id, s, mirror, credentials, problem):
    sid = s["id"]
    read = SourceRead()
    try:
        git.ensure_mirror(s["git_url"], mirror, token_file=credentials)
        names = [b.strip() for b in s["branches"].split(",") if b.strip()] or [git.default_branch(mirror)]
        for branch in names:
            if not git.branch_exists(mirror, branch):
                read.unread = True
                R.add_source_read(conn, run_id=run_id, source_id=sid, branch=branch, ok=False, error="branch not found")
                problem("git", f"branch {branch} not found")
                continue
            sha, when = git.head(mirror, branch)
            read.commit = read.commit or sha
            read.commit_date = max(read.commit_date, when)
            R.add_source_read(conn, run_id=run_id, source_id=sid, branch=branch, sha=sha, date=when, ok=True)
        if not read.commit:
            raise git.GitError("no readable branch")
    except (git.GitError, OSError) as exc:
        R.add_source_read(conn, run_id=run_id, source_id=sid, branch="", ok=False, error=str(exc))
        problem("git", str(exc))
        return SourceRead(unread=True)
    return read


def _fetch_docs(conn, run_id, name, p, s, old, work, mirror, read, problem):
    pid, sid = p["id"], s["id"]
    checkout = work / "checkout" / str(pid) / s["key"]
    try:
        gates = {g["key"] for g in R.gates(conn, pid)}
        dashboard = p["dashboard_json_path"] if p["dashboard_source_id"] == sid else ""
        wbs_path = p["wbs_path"] if p["wbs_source_id"] == sid else ""
        doc_path = "aidlc-docs" if s["role"] == "DOCS" else ""
        paths = {kind: path for kind, path in (("AIDLC", doc_path), ("DASHBOARD", dashboard), ("WBS", wbs_path)) if path}
        read.mapping = json.dumps([s["git_url"], s["role"], s["branches"], dashboard, wbs_path,
                                   p["wbs_mapping"] if wbs_path else "", sorted(gates) if wbs_path else []])
        if name != "BASELINE" and old and old["mapping"] == read.mapping:
            changed = paths.values()
            if read.commit == old["commit_sha"]:
                changed = ()
            elif paths:
                try:
                    diff = git.run_git(["--git-dir", str(mirror), "diff", "--name-only", "-z",
                                        old["commit_sha"], read.commit, "--", *paths.values()])
                    changed = diff.decode(errors="replace").split("\0")
                except git.GitError:
                    pass  # a rewritten history may no longer have the previous commit
            read.unchanged = {kind for kind, path in paths.items()
                              if not any(file == path or file.startswith(path + "/") for file in changed)}
            if "DASHBOARD" in read.unchanged:
                read.dashboard_updated = old["dashboard_updated"]
        changed_paths = {kind: path for kind, path in paths.items() if kind not in read.unchanged}
        if changed_paths:
            git.export(mirror, read.commit, checkout, sorted(set(changed_paths.values())))
        params = {"source_id": sid, "commit": read.commit, "project_id": pid, "snapshot_id": 0}
        if "AIDLC" in changed_paths and aidlc.probe(checkout):
            read.rows.merge(aidlc.extract(checkout, **params))
        if "DASHBOARD" in changed_paths:
            rows, read.dashboard_updated = aidlc.extract_dashboard(checkout, dashboard, **params)
            read.rows.merge(rows)
        if "WBS" in changed_paths:
            read.rows.merge(wbs.extract(checkout, wbs_path, p["wbs_mapping"], gate_keys=gates, **params))
        read.read = True
    except (git.GitError, OSError) as exc:
        R.add_source_read(conn, run_id=run_id, source_id=sid, branch="", ok=False, error=str(exc))
        problem("git", str(exc))
        return SourceRead(unread=True)
    return read
def _draft(config, draft, run_id):
    """Copy the current inputs into an isolated store used during model calls."""
    db.migrate(draft)
    draft.execute("PRAGMA foreign_keys = OFF")
    draft.execute("ATTACH DATABASE ? AS live", (str(config.db_path),))
    draft.execute("BEGIN")
    with draft:
        previous = draft.execute("SELECT snapshot_id FROM live.current_snapshot").fetchone()
        draft.execute("DELETE FROM main.setting")
        for table in db.HAND_TABLES:
            draft.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table}")
        draft.execute("INSERT INTO main.run SELECT * FROM live.run WHERE id = ?", (run_id,))
        if previous:
            for table in R.CARRY_TABLES:
                draft.execute(f"INSERT INTO main.{table} SELECT * FROM live.{table} WHERE snapshot_id = ?", previous)
    draft.execute("DETACH DATABASE live")
    return previous[0] if previous else None


def _prose_inputs(conn, conn_logger, config, run_id, name, project, sources, selected, fetched, previous, snap, work, problems):
    pid = project["id"]
    checkpoints = _checkpoints(conn, snap)
    inputs = []
    for sid, source in sources[pid].items():
        if selected and source["key"] != selected:
            continue
        docs = checkpoints.get((sid, "DOCS"))
        reads = {part for part in SOURCE_PARTS if (sid, part) in fetched and fetched[sid, part].read}
        if name == "BASELINE" and not reads:
            continue
        checkout = work / "checkout" / str(pid) / source["key"]
        mirror = config.data_dir / "mirrors" / f"{sid}.git"
        github_dir = work / "prose-github" / str(pid) / source["key"]
        marker = assessment.previous_read(conn, previous, sid)
        prior_commit = marker["commit_sha"] if marker else ""
        docs_available = docs and (not docs["unread"] or "DOCS" in reads)
        commit = docs["commit_sha"] if docs_available else prior_commit
        docs_read = bool(commit and docs_available and source["role"] == "DOCS"
                         and (name == "BASELINE" or commit != prior_commit))
        try:
            if docs_read and (name == "PROSE" or docs["run_id"] != run_id):
                checkout = work / "prose-checkout" / str(pid) / source["key"]
                git.export(mirror, commit, checkout, ["aidlc-docs"])
        except (git.GitError, OSError) as exc:
            _source_problem(conn_logger, run_id, project, source, "prose", str(exc), problems, stage="ST-4")
            continue
        through = {}
        for part in ("PULLS", "ISSUES"):
            read = checkpoints.get((sid, part))
            key = f"{part.lower()}_read_at"
            if not read or not read["read_at"] or (name == "BASELINE" and part not in reads):
                continue
            if name == "PROSE" and marker and read["read_at"] <= marker[key]:
                continue
            through[part] = read["read_at"]
            objects = conn.execute("SELECT payload FROM github_input WHERE snapshot_id = ? AND source_id = ? AND part = ? ORDER BY number",
                                   (snap, sid, part))
            github_dir.mkdir(parents=True, exist_ok=True)
            (github_dir / f"{part.lower()}.json").write_text(json.dumps([json.loads(row[0]) for row in objects]), encoding="utf-8")
        if docs_read or through or commit != prior_commit:
            inputs.append(assessment.Source(sid, commit, checkout, mirror, github_dir, docs_read, through))
    return inputs


def _assess(conn, config, run_id, name, projects, sources, source_key, fetched, now, local_now, work, model_call, problems,
            progress):
    prose, judgments = {}, {}
    budget = assessment.ModelBudget(conn, config, model_call, name == "BASELINE")
    with closing(db.connect(":memory:")) as draft:
        previous = _draft(config, draft, run_id)
        # Reserve the old ID in the draft so candidate rows have a separate snapshot ID.
        if previous is not None:
            draft.execute("INSERT INTO snapshot(id, run_id, created_at) VALUES (?, ?, ?)", (previous, run_id, R.stamp(now)))
        snap = R.new_snapshot(draft, run_id, now)
        _merge(draft, previous, snap, run_id, name, projects, sources, source_key, fetched, {}, local_now)
        eligible = [p for p in projects if p["prose_reading"] and sources[p["id"]]]
        for p in eligible:
            pid = p["id"]
            prefix = f"{p['key']} · " if name == "BASELINE" or len(eligible) > 1 else ""
            holidays = _holidays(draft, pid)
            if name in ("BASELINE", "PROSE"):
                progress.step(prefix + MODEL_STEP)
                report = progress.reporter(prefix)
                inputs = _prose_inputs(draft, conn, config, run_id, name, p, sources, source_key, fetched, previous, snap, work, problems)
                for source in inputs:
                    draft.execute("DELETE FROM fact WHERE snapshot_id = ? AND src_source_id = ? AND read_by = 'MODEL'", (snap, source.id))
                    draft.execute("DELETE FROM model_source WHERE snapshot_id = ? AND source_id = ?", (snap, source.id))
                    draft.execute("DELETE FROM blocker WHERE snapshot_id = ? AND src_source_id = ? AND kind = 'STATED'", (snap, source.id))
                ok = assessment.read(draft, conn, run_id, snap, previous, p, inputs, work, name == "BASELINE", budget,
                                     progress=lambda done, total: report(MODEL_STEP, done, total))
                if not ok:
                    problems.append(f"{p['key']}: some project prose could not be read")
                assessment.stated_blockers(draft, snap, previous, pid, local_now.date(), holidays, source_ids={s.id for s in inputs})
                if inputs and name == "BASELINE":
                    _rebuild_links(draft, previous, snap, local_now.date())
                for source in inputs:
                    facts = [dict(row) for row in draft.execute(
                        "SELECT * FROM fact WHERE snapshot_id = ? AND src_source_id = ? AND read_by = 'MODEL'", (snap, source.id))]
                    for fact in facts:
                        del fact["id"]
                    marker = assessment.previous_read(draft, snap, source.id)
                    prose[source.id] = (facts, dict(marker) if marker else None)
                progress.finish_step("DONE" if ok else "FAILED")
            if name in ("BASELINE", "HEALTH"):
                if name == "BASELINE":
                    progress.step(prefix + HEALTH_STEP)
                proposals, contexts, allowed = assessment.proposals_for(draft, snap, p, local_now.date(), holidays, _unread(draft, snap, pid))
                work.mkdir(parents=True, exist_ok=True, mode=0o700)
                ok = assessment.judge_with_model(conn, run_id, pid, proposals, contexts, allowed, work, budget)
                if not ok:
                    problems.append(f"{p['key']}: some health proposals use rules only after a model problem")
                fact_keys = {r["id"]: R.fact_key(r) for r in R.rows(draft, "fact", snap, pid)}
                for proposal in proposals:
                    if proposal["produced_by"] == "MODEL":
                        judgments[proposal["gate_id"]] = (proposal, fact_keys)
                if name == "BASELINE":
                    progress.finish_step("DONE" if ok else "FAILED")
    return prose, judgments


def _publish_health(conn, previous, snap, projects, local_now, judgments, *, preserve):
    if preserve:
        previous_keys = {r["id"]: R.fact_key(r) for r in R.snapshot_rows(conn, "fact", previous)}
        judgments = {r["gate_id"]: (dict(r, reasons=json.loads(r["reasons"])), previous_keys)
                     for r in R.snapshot_rows(conn, "proposal", previous) if r["produced_by"] == "MODEL"}
    for p in projects:
        pid = p["id"]
        proposals, _, allowed = assessment.proposals_for(conn, snap, p, local_now.date(), _holidays(conn, pid), _unread(conn, snap, pid),
                                                         all_open=preserve)
        fact_ids = {R.fact_key(r): r["id"] for r in R.rows(conn, "fact", snap, pid)}
        for proposal in proposals:
            gate = proposal["gate_id"]
            if gate in judgments and gate in allowed:
                saved, keys = judgments[gate]
                ids = {old: fact_ids[key] for old, key in keys.items() if key in fact_ids and fact_ids[key] in allowed[gate]}
                reasons = list(R.remap_reasons(json.dumps(saved["reasons"]), ids))
                if reasons and assessment.judge.VALUES.index(saved["value"]) >= assessment.judge.VALUES.index(proposal["floor"]):
                    proposal.update(value=saved["value"], reasons=reasons, produced_by="MODEL")
        R.insert_many(conn, "proposal", [{**p, "snapshot_id": snap, "reasons": json.dumps(p["reasons"])} for p in proposals])


def _github_inputs(conn, previous, snap, sid, part, objects):
    """Keep the text timestamp when GitHub only changed metadata."""
    if not objects:
        return []
    prior = {row["number"]: row["payload"] for row in conn.execute(
        "SELECT number, payload FROM github_input WHERE snapshot_id = ? AND source_id = ? AND part = ?",
        (previous, sid, part),
    )} if previous else {}
    inputs = []
    for number, payload in objects.items():
        payload = {**payload, "pr": dict(payload["pr"])} if part == "PULLS" else dict(payload)
        if number in prior:
            old = json.loads(prior[number])
            item, old_item = (payload["pr"], old["pr"]) if part == "PULLS" else (payload, old)
            item["pmd_updated_at"] = item.get("updated_at") or ""
            if all(item.get(key) == old_item.get(key) for key in ("title", "body")):
                item["updated_at"] = old_item.get("updated_at", "")
            # Comment endpoints return a delta; timeline and sub-issues return the whole list.
            deleted = set(old.get("deleted_inputs", ())) | set(payload.get("deleted_inputs", ()))
            for field in ("comments", "review_comments"):
                new = object_list(payload.get(field))
                deleted -= {f"{field}:{c['id']}" for c in new if c.get("id")}
                saved = object_list(old.get(field))
                if isinstance(saved, list) or isinstance(new, list):
                    comments = {c.get("id") or c.get("html_url"): c for c in (*saved, *new)}
                    payload[field] = [c for c in comments.values() if f"{field}:{c.get('id')}" not in deleted]
            if deleted:
                payload["deleted_inputs"] = sorted(deleted)
            for field in ("timeline", "sub_issues"):
                if field not in payload and field in old:
                    payload[field] = old[field]
        inputs.append({"snapshot_id": snap, "source_id": sid, "part": part, "number": number, "payload": json.dumps(payload)})
    return inputs


def _merge(conn, previous, snap, run_id, name, projects, sources, source_key, fetched, prose, local_now, *, publish_work=False):
    """Apply the prepared source reads to whichever snapshot precedes this one."""
    scope = {p["id"]: p for p in projects}
    parts = SOURCE_PARTS if name == "BASELINE" else (name,) if name in SOURCE_PARTS else ()
    checkpoints = _checkpoints(conn, previous)
    fetched = {key: value for key, value in fetched.items()
               if key not in checkpoints or checkpoints[key]["run_id"] <= run_id}
    old_markers = {r["source_id"]: r for r in R.snapshot_rows(conn, "model_source", previous)}
    prose = {sid: value for sid, value in prose.items()
             if sid not in old_markers or (old_markers[sid]["run_id"] or 0) <= run_id}
    open_pulls = {(r["source_id"], r["number"]) for r in R.snapshot_rows(conn, "pr_state", previous)
                  if r["state"] == "OPEN"} if name == "PULLS" else set()
    stamp, scope_key = conn.execute("SELECT started_at, scope FROM run WHERE id = ?", (run_id,)).fetchone()
    item_links = {}
    for pid in scope if name in ("BASELINE", "DOCS", "PULLS") else ():
        links = R.evidence_links(conn, [row["id"] for row in R.evidence(conn, pid)])
        item_links.update({key: {link["kind"] for link in values} for key, values in links.items()})

    def disposition(table, row, pid):
        if table == "link" or table == "blocker" and row["kind"] in ("LINK_OPEN", "CONFLICT"):
            return "replace" if name in LINK_REFRESH else "keep"
        if table == "change":
            replaces_changes = name in ("DIGEST", "BASELINE") and (pid in scope or (pid is None and not scope_key))
            return "replace" if replaces_changes else "keep"
        if pid not in scope:
            return "keep"
        if table == "proposal":
            return "replace" if name in HEALTH_REFRESH else "keep"
        if table == "item_state":
            kinds = item_links.get(row["evidence_item_id"])
            if name == "BASELINE" or ("PULLS" in parts and kinds and kinds & PR_LINKS):
                return "replace"
            return "replace" if "DOCS" in parts and (not kinds or kinds & DOC_LINKS) else "keep"
        if table == "unmatched_name":
            part = "PULLS" if row["kind"] == "GITHUB" else "DOCS"
            if part in parts and (not source_key or any(
                (sid, part) in fetched and fetched[sid, part].read for sid in sources[pid]
            )):
                return "replace"
            return "keep"

        sid = row.get("src_source_id", row.get("source_id"))
        if table == "model_source" or table == "fact" and row.get("read_by") == "MODEL" or table == "blocker" and row["kind"] == "STATED":
            if sid in prose:
                return "replace"
            if name in ("BASELINE", "PROSE") and not source_key and sid not in sources[pid]:
                return "replace"
            if table == "fact" and name == "BASELINE":
                owner = "DOCS" if row["src_path"] else "ISSUES" if row["src_object"] == "ISSUE" else "PULLS"
                read = fetched.get((sid, owner))
                if read and not read.read:
                    return "unread"
            return "keep"

        part = TABLE_PARTS.get(table)
        if table in ("source_checkpoint", "github_input"):
            part = row["part"]
        elif table in ("fact", "blocker"):
            part = "PULLS" if row.get("src_object") else "DOCS"
        if part not in parts:
            return "keep"
        if sid is None:
            return "replace"  # hand task blockers
        if sid not in sources[pid] or part in ("PULLS", "ISSUES") and not sources[pid][sid]["github_repo"]:
            return "keep" if source_key else "replace"
        read = fetched.get((sid, part))
        if read is None:
            return "keep"
        if table == "source_checkpoint":
            return "replace"
        if not read.read:
            return "unread"
        if part == "DOCS":
            if table == "blocker" or table == "fact" and row["kind"] in (
                "source.disagreement", "source.stale_input", "blocker.program"
            ):
                return "replace"
            if table == "task_state":
                group = "WBS"
            elif table == "unit_state" or (table == "unit_stage_state" and row["src_path"] == scope[pid]["dashboard_json_path"]):
                group = "DASHBOARD"
            else:
                group = "AIDLC"
            return "read" if group in read.unchanged else "replace"
        if part in ("PULLS", "ISSUES") and name != "BASELINE":
            if table in ("fact", "blocker"):  # derived from the merged PR set
                return "replace"
            number = row["pr_number"] if table == "review_state" else row["number"]
            if number not in read.objects and (part != "PULLS" or (sid, number) not in open_pulls):
                return "read"
        return "replace"

    R.carry_over(conn, previous, snap, lambda table, row: disposition(table, dict(row), row["owner_project"]))
    for p in projects:
        pid = p["id"]
        pending = Result()
        for sid in sources[pid]:
            for part in parts:
                read = fetched.get((sid, part))
                if read is None:
                    continue
                old = checkpoints.get((sid, part))
                R.insert(conn, "source_checkpoint", {
                    "snapshot_id": snap, "source_id": sid, "part": part, "run_id": run_id,
                    "read_at": stamp if read.read else old["read_at"] if old else "",
                    "unread": int(read.unread),
                    "commit_sha": read.commit if read.read else old["commit_sha"] if old else "",
                    "commit_date": read.commit_date if read.read else old["commit_date"] if old else "",
                    "mapping": read.mapping if read.read else old["mapping"] if old else "",
                    "dashboard_updated": read.dashboard_updated if read.read else old["dashboard_updated"] if old else "",
                })
                pending.merge(read.rows)
                R.insert_many(conn, "github_input", _github_inputs(conn, previous, snap, sid, part, read.objects))
            if sid in prose:
                facts, marker = prose[sid]
                R.insert_many(conn, "fact", [{**fact, "snapshot_id": snap} for fact in facts])
                if marker:
                    R.insert(conn, "model_source", {**marker, "snapshot_id": snap, "run_id": run_id})
        _match_people(conn, pending, snap, pid)
        if "PULLS" in parts:
            _carry_requested_at(conn, pending, previous, pid)
        for table, rows in pending.rows.items():
            if table != "unmatched_name":
                R.insert_many(conn, table, [{**r, "snapshot_id": snap} for r in rows])

        def replace(table, row):
            return disposition(table, row, pid) == "replace"

        if {"PULLS", "DOCS"} & set(parts):
            # Rebuild the affected categories from the whole merged project, including unread sources.
            names = Result({table: [dict(r) for r in R.rows(conn, table, snap, pid)]
                            for table in ("unit_state", "task_state", "pr_state", "review_state")})
            _match_people(conn, names, snap, pid)
            R.insert_many(conn, "unmatched_name", [r for r in names.rows.get("unmatched_name", [])
                                                   if replace("unmatched_name", r)])
            _compare(conn, p, snap, previous, local_now.date(), _holidays(conn, pid), parts, replace)
        if name in ("BASELINE", "PROSE"):
            assessment.stated_blockers(conn, snap, previous, pid, local_now.date(), _holidays(conn, pid),
                                       source_ids=prose.keys())

    if name in LINK_REFRESH:
        items, repositories, links, problems = _rebuild_links(conn, previous, snap, local_now.date())
        if publish_work:
            for problem in problems:
                R.add_problem(conn, run_id=run_id, stage="ST-2", adapter=problem.adapter,
                              path=problem.path, reason=problem.reason)
            if {"PULLS", "ISSUES"} & set(parts):
                _update_work(conn, snap, stamp, fetched, items, repositories, links)


def _rebuild_links(conn, previous, snap, today):
    projects = {p["id"]: p for p in R.projects(conn)}
    sources = {s["id"]: s for pid in projects for s in R.sources(conn, pid) if s["github_repo"]}
    objects = {(row["source_id"], row["part"], row["number"]): json.loads(row["payload"])
               for row in R.snapshot_rows(conn, "github_input", snap) if row["source_id"] in sources}
    items = {}
    for table, kind, part in (("pr_state", "PR", "PULLS"), ("issue_state", "ISSUE", "ISSUES")):
        for row in conn.execute(f"SELECT * FROM {table} WHERE snapshot_id = ?", (snap,)):
            sid, number = row["source_id"], row["number"]
            if sid in sources:
                items[sid, kind, number] = {"kind": kind, "row": dict(row),
                                            "payload": objects.get((sid, part, number), {"pr": {}} if kind == "PR" else {})}
    derived = link_adapter.extract(items, sources, projects, map(dict, R.snapshot_rows(conn, "fact", snap)))
    links = derived.rows.get("link", [])
    conn.execute("DELETE FROM link WHERE snapshot_id = ?", (snap,))
    R.insert_many(conn, "link", [dict(row, snapshot_id=snap) for row in links])

    def is_open(key):
        return key in items and items[key]["row"]["state"].upper() == "OPEN"

    def blocker(key, kind, detail):
        row = items[key]["row"]
        return {"snapshot_id": snap, "project_id": row["project_id"], "kind": kind, "subject_type": key[1],
                "subject_key": str(key[2]), "detail": detail, "since": today.isoformat(),
                **{col: row[col] for col in R.SRC_COLUMNS}}

    prior = {(r["kind"], r["src_source_id"], r["subject_type"], r["subject_key"], r["detail"]): r["since"]
             for r in R.snapshot_rows(conn, "blocker", previous) if r["kind"] in ("LINK_OPEN", "CONFLICT")}
    found = [blocker(key, "CONFLICT", "GitHub reports a merge conflict")
             for key, item in items.items() if key[1] == "PR" and item["row"]["merge_status"] == "dirty" and is_open(key)]
    for link in links:
        if link["kind"] not in ("DEPENDS_ON", "STACKED_ON"):
            continue
        start, target = link_adapter.endpoints(link)
        if is_open(start) and is_open(target):
            repo = sources[target[0]]["github_repo"]
            found.append(blocker(start, "LINK_OPEN", f"{repo}#{target[2]} is open"))
    conn.execute("DELETE FROM blocker WHERE snapshot_id = ? AND kind IN ('LINK_OPEN', 'CONFLICT')", (snap,))
    holidays = {pid: _holidays(conn, pid) for pid in {b["project_id"] for b in found}}
    for row in found:
        key = (row["kind"], row["src_source_id"], row["subject_type"], row["subject_key"], row["detail"])
        row["since"] = prior.get(key, row["since"])
        row["age_days"] = working_days_between(date.fromisoformat(row["since"]), today, holidays[row["project_id"]])
    # DEPENDS_ON and STACKED_ON may both point to the same open PR.
    R.insert_many(conn, "blocker", list({(r["src_source_id"], r["subject_type"], r["subject_key"], r["kind"], r["detail"]): r
                                        for r in found}.values()))
    return items, sources, links, derived.problems


def _update_work(conn, snap, stamp, fetched, items, sources, links):
    owners = {pid: W.owner_logins(conn, pid)[0] for pid in {source["project_id"] for source in sources.values()}}
    if not any(owners.values()):
        return
    reviews = {}
    for row in conn.execute("SELECT * FROM review_state WHERE snapshot_id = ? ORDER BY reviewer_raw", (snap,)):
        reviews.setdefault((row["source_id"], "PR", row["pr_number"]), []).append(dict(row))
    def owner_items():
        return W.my_prs(conn)["items"] + W.my_issues(conn)["items"]

    def identity(item):
        return item["source_id"], item["kind"], item["number"]

    prior = {identity(item) for item in owner_items() if item["github_state"] == "OPEN"}
    service_poll = W.setting(conn, "agent_service_polled_at")
    seen_pulls = {}
    for key, item in items.items():
        sid, kind, number = key
        read = fetched.get((sid, "PULLS"))
        if kind != "PR" or not read or not read.read or number not in read.objects:
            continue
        for role in ("PR", "REVIEW_OWED"):
            source = sources[sid]
            if role == "PR" and service_poll and conn.execute("""
                SELECT 1 FROM work_item WHERE source_id = ? AND kind = 'PR' AND number = ? AND checked_at > ?
            """, (sid, number, stamp)).fetchone():
                # An overlapping poll has already published a newer work item.
                continue
            outcome = W.update_item(conn, source, item["row"], item["payload"], role,
                                    owners[source["project_id"]], reviews.get(key, []), stamp)
            if role == "PR" and outcome:
                seen_pulls[key] = outcome

    closing = {}
    for link in links:
        if link["kind"] != "CLOSES":
            continue
        start, target = link_adapter.endpoints(link)
        if start in items and items[start]["row"]["state"] == "OPEN":
            classification = seen_pulls.get(start)
            if not classification:
                saved = conn.execute("SELECT state, turn, details, github_state FROM work_item "
                                     "WHERE source_id = ? AND kind = ? AND number = ?", start).fetchone()
                if saved and saved["github_state"] == "OPEN":
                    classification = work_state.State(saved["state"], saved["turn"],
                                                      json.loads(saved["details"]).get("turn_reviewer", ""))
                else:
                    classification = work_state.pr_state(items[start]["row"], reviews=reviews.get(start, ()))
            closing.setdefault(target, []).append({
                "classification": classification, "item": {"source_key": sources[start[0]]["key"],
                "repository": sources[start[0]]["github_repo"], "number": start[2], "title": items[start]["row"]["title"],
                "url": items[start]["row"]["src_url"], "state": classification.state},
            })
    for key, item in items.items():
        sid, kind, number = key
        if kind != "ISSUE":
            continue
        read = fetched.get((sid, "ISSUES"))
        observed = bool(read and read.read and number in read.objects)
        if observed or key in prior:
            candidates = sorted(closing.get(key, ()), key=lambda value: (
                value["item"]["repository"], value["item"]["number"]))
            chosen = next(iter(candidates), None)
            if not chosen:
                # A draft created after publication is a work item before the
                # pulls feed has published its first snapshot row.
                saved = conn.execute("""
                    SELECT json_extract(details, '$.closing_pr') FROM work_item
                    WHERE source_id = ? AND kind = 'ISSUE' AND number = ?
                """, (sid, number)).fetchone()
                if saved and saved[0]:
                    linked = json.loads(saved[0])
                    if linked["repository"] == sources[sid]["github_repo"] and (sid, "PR", linked["number"]) not in items:
                        pr = conn.execute("""
                            SELECT state, turn FROM work_item WHERE source_id = ? AND kind = 'PR'
                              AND number = ? AND github_state = 'OPEN'
                        """, (sid, linked["number"])).fetchone()
                        if pr:
                            chosen = {"item": linked, "classification": work_state.State(pr["state"], pr["turn"])}
            source = sources[sid]
            W.update_item(conn, source, item["row"], item["payload"], kind, owners[source["project_id"]], [], stamp,
                          closing_pr=chosen, observed=observed)
    keys = {identity(item) for item in owner_items()}
    link_stamp = conn.execute("SELECT created_at FROM snapshot WHERE id = ?", (snap,)).fetchone()[0]
    W.replace_links(conn, keys, links, link_stamp, removed=prior - keys)


def _holidays(conn, pid):
    return {date.fromisoformat(day) for day in R.holidays(conn, pid)}


def _unread(conn, snap, pid):
    rows = conn.execute("SELECT 1 FROM source_checkpoint c JOIN source s ON s.id = c.source_id "
                        "WHERE c.snapshot_id = ? AND s.project_id = ? AND s.enabled AND c.unread LIMIT 1", (snap, pid))
    return rows.fetchone() is not None or any(
        row["carried_over"] for table in R.SOURCE_TABLES for row in R.rows(conn, table, snap, pid)
        if table != "fact" or row["read_by"] != "MODEL"
    )


def _write_changes(conn, run_id, name, snap, current, projects, now, local_now):
    if name not in ("BASELINE", "DIGEST"):
        return None
    day = local_now.date()
    previous = digest.previous_daily(conn, local_day_bounds(day, local_now.tzinfo)[0]) if name == "DIGEST" else current
    changes = digest.changes(conn, snap, previous, projects, hand_through=R.stamp(now))
    R.insert_many(conn, "change", changes)
    if name != "DIGEST" or conn.execute("SELECT 1 FROM digest WHERE day = ?", (day.isoformat(),)).fetchone():
        return None
    text, cards = digest.build(conn, run_id, snap, projects, day, changes, local_now)
    R.insert(conn, "digest", {"snapshot_id": snap, "day": day.isoformat(), "text": text, "cards": json.dumps(cards),
                              "changes": json.dumps(changes), "projects": json.dumps([p["id"] for p in projects])})
    conn.execute("UPDATE snapshot SET daily = 1 WHERE id = ?", (snap,))
    return text


def _write_digest_file(conn, config, run_id, day, text):
    try:
        folder = config.data_dir / "digests"
        folder.mkdir(mode=0o700, exist_ok=True)
        temp = folder / f".{day}.{run_id}.tmp"
        temp.write_text(text, encoding="utf-8")
        temp.replace(folder / f"{day}.txt")
    except OSError:
        R.add_problem(conn, run_id=run_id, stage="ST-8", adapter="digest", reason="Could not write the digest file. The digest is available on Changes.")


def _match_people(conn, result: Result, snap: int, project_id: int) -> None:
    index = R.people_index(conn)
    unmatched: dict[tuple[str, str], str] = {}
    pairs = (("task_state", "owner_raw", "owner_person_id", "WBS"), ("pr_state", "author_raw", "author_person_id", "GITHUB"),
             ("review_state", "reviewer_raw", "reviewer_person_id", "GITHUB"), ("unit_state", "lead_raw", "lead_person_id", "DOC"))
    for table, raw, pid, kind in pairs:
        for row in result.rows.get(table, []):
            name = (row.get(raw) or "").strip()
            if not name:
                continue
            person = index.get(name.lower())
            row[pid] = person
            if person is None:
                unmatched.setdefault((kind, name), table)
    for (kind, name), seen in unmatched.items():
        result.add("unmatched_name", {"snapshot_id": snap, "project_id": project_id, "kind": kind, "value": name, "seen_in": seen})


def _carry_requested_at(conn, result: Result, prev_id: int | None, project_id: int) -> None:
    """When GitHub gave no request time, keep the first time a pending review was seen."""
    previous = {(r["source_id"], r["pr_number"], r["reviewer_raw"]): r["requested_at"]
                for r in R.previous_rows(conn, "review_state", prev_id, project_id) if r["state"] == "PENDING"}
    for row in result.rows.get("review_state", []):
        if row["state"] == "PENDING" and not row.get("requested_at"):
            row["requested_at"] = previous.get((row["source_id"], row["pr_number"], row["reviewer_raw"]), "") or R.stamp()


def _compare(conn, p, snap, prev_id, today, holidays, parts, replace):
    checkpoints = R.snapshot_rows(conn, "source_checkpoint", snap)
    docs = [r for r in checkpoints if r["owner_project"] == p["id"] and r["part"] == "DOCS"]
    dashboard_updated = next((r["dashboard_updated"] for r in docs if r["source_id"] == p["dashboard_source_id"]), "")
    newest_commit = max((r["commit_date"] for r in docs), default="")
    pid = p["id"]
    rows = {t: [dict(r) for r in R.rows(conn, t, snap, pid)] for t in ("pr_state", "review_state", "task_state", "unit_state", "unit_stage_state")}
    hand_tasks = [dict(r) for r in R.hand_tasks(conn, pid)]
    wait_days = int(R.setting(conn, "review_wait_days", "2") or 2)
    found = compare.blockers(prs=rows["pr_state"] if "PULLS" in parts else [],
                             reviews=rows["review_state"] if "PULLS" in parts else [],
                             tasks=rows["task_state"] if "DOCS" in parts else [],
                             hand_tasks=hand_tasks if "DOCS" in parts else [],
                             units=rows["unit_state"] if "DOCS" in parts else [],
                             today=today, holidays=holidays, review_wait_days=wait_days)
    found = [b for b in found if replace("blocker", b)]
    compare.carry_since(found, R.previous_rows(conn, "blocker", prev_id, pid))
    R.insert_many(conn, "blocker", [{"snapshot_id": snap, "project_id": pid, **b} for b in found])

    # R-D1: the unit's stage from its folders against the stage the dashboard file names.
    order = [s.key for s in aidlc.STAGES]
    facts = []
    prs = rows["pr_state"] if "PULLS" in parts else []
    for row in [*prs, *found]:
        if not (row.get("src_path") or row.get("src_url")):
            continue
        kind = row.get("subject_type", "PR")
        key = row.get("subject_key", str(row.get("number", "")))
        if kind == "PR":
            key = f"{row['src_source_id']}#{key}"
        facts.append({"snapshot_id": snap, "project_id": pid, "subject_type": kind, "subject_key": key,
                      "kind": "blocker.program" if "detail" in row else "pr.status",
                      "value": json.dumps({"text": row.get("detail") or row.get("title", ""), "state": row.get("state", "")}),
                      **{k: row.get(k) for k in R.SRC_COLUMNS}})
    for u in rows["unit_state"] if "DOCS" in parts else ():
        by_folder = compare.current_stage_by_artifacts(u["unit"], rows["unit_stage_state"], order)
        named = aidlc.stage_of_text(f"{u['status']} {u['stage']}")
        if by_folder and named and named.key != by_folder and order.index(by_folder) > order.index(named.key):
            facts.append({"snapshot_id": snap, "project_id": pid, "subject_type": "unit", "subject_key": u["unit"],
                          "kind": "source.disagreement",
                          "value": json.dumps({"field": "stage", "folders": by_folder, "dashboard": named.key,
                                               "dashboard_updated": dashboard_updated}),
                          **{k: u[k] for k in R.SRC_COLUMNS}})
    if "DOCS" in parts and dashboard_updated and compare.is_stale_input(dashboard_updated, newest_commit, today, holidays,
                                                     int(R.setting(conn, "stale_input_days", "3") or 3)):
        src = next(({k: u[k] for k in R.SRC_COLUMNS} for u in rows["unit_state"]), None)
        if src:
            facts.append({"snapshot_id": snap, "project_id": pid, "subject_type": "file", "subject_key": p["dashboard_json_path"],
                          "kind": "source.stale_input", "value": json.dumps({"updated": dashboard_updated, "newest_commit": newest_commit}),
                          **{**src, "src_line_from": None, "src_line_to": None}})
    R.insert_many(conn, "fact", [f for f in facts if replace("fact", f)])

    items = R.evidence(conn, pid)
    links = R.evidence_links(conn, [i["id"] for i in items])
    states = []
    for item in items:
        if not replace("item_state", {"evidence_item_id": item["id"]}):
            continue
        state, reason = compare.item_state(links[item["id"]], tasks=rows["task_state"], hand_tasks=hand_tasks, prs=rows["pr_state"],
                                           unit_states=rows["unit_state"], unit_stages=rows["unit_stage_state"])
        states.append({"snapshot_id": snap, "evidence_item_id": item["id"], "run_state": state, "reason": reason})
    R.insert_many(conn, "item_state", states)
