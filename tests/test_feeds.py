"""Scheduler and feed publication with invented data and stubbed sources."""

import json
from datetime import timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from pmd.cli import main
from pmd.data import hand, run as records, views
from pmd.rules import schedule
from pmd.run import controller
from pmd.run.lock import exclusive
from pmd.sources.github import ReadOnlyGitHub

from .conftest import NOW, post
from .fixtures import STATE, WBS, aidlc_files, saved_pulls, write
from .test_phase3 import model_answer
from .test_run import SAT, WED, rows


def test_due_intervals_and_times():
    pulls = schedule.settings("pulls", lambda key, default: default)
    opening = WED.replace(hour=8)
    assert not schedule.due(opening - timedelta(seconds=1), None, pulls)
    assert schedule.due(opening, None, pulls)
    assert not schedule.due(opening + timedelta(minutes=14), opening, pulls)
    assert schedule.due(opening + timedelta(minutes=15), opening, pulls)
    assert not schedule.due(opening.replace(hour=20), None, pulls)
    assert not schedule.due(SAT.replace(hour=9), None, pulls)
    assert not schedule.due(opening, None, dict(pulls, enabled="0"))
    health = schedule.settings("health", lambda key, default: default)
    morning = opening.replace(hour=7)
    assert not schedule.due(morning - timedelta(seconds=1), None, health)
    assert schedule.due(morning, morning - timedelta(days=1), health)
    assert not schedule.due(morning, morning, health)
    assert not schedule.due(SAT.replace(hour=9), None, health)


def enable_feeds(conn, *enabled):
    hand.set_setting(conn, "schedule_enabled", "1")
    for name in schedule.FEEDS:
        hand.set_setting(conn, f"feed.{name}.enabled", "1" if name in enabled else "0")


def finished_run(conn, name, result, start, *, end=None, cost=0, scope=""):
    run_id = records.start_run(conn, "HAND", scope, False, start, feed=name)
    conn.execute("UPDATE run SET result = ?, ended_at = ?, model_cost = ? WHERE id = ?",
                 (result, records.stamp(end or start), cost, run_id))
    return run_id


def test_partial_runs_follow_interval_and_daily_schedules(config, conn):
    hand.create_project(conn, "MANUAL", "Invented")
    enable_feeds(conn, "docs", "health")
    opening = WED.replace(hour=8)
    finished_run(conn, "DOCS", "OK", opening - timedelta(days=1))
    partial = finished_run(conn, "DOCS", "PARTIAL", opening)
    finished_run(conn, "HEALTH", "PARTIAL", opening.replace(hour=7))
    assert views.feed_status(conn)["docs"]["last_success"]["id"] == partial
    assert list(controller.tick(config, trigger="schedule", now=opening + timedelta(minutes=59))) == []
    assert [name for name, _ in controller.tick(config, trigger="schedule", now=opening + timedelta(hours=1))] == ["docs"]
    tomorrow = opening.replace(hour=7) + timedelta(days=1)
    assert [name for name, _ in controller.tick(config, trigger="schedule", now=tomorrow)] == ["health"]


def test_scheduled_tick_is_off_until_enabled(config, conn):
    hand.create_project(conn, "DEMO", "Invented")
    moment = WED.replace(hour=9)
    assert hand.get_setting(conn, "schedule_enabled") == "0"
    assert list(controller.tick(config, trigger="schedule", now=moment)) == [
        ("", controller.Outcome(None, "SKIPPED", "Scheduled reads are off")),
    ]
    assert views.feed_history(conn) == []
    enable_feeds(conn, "docs")
    assert [(name, outcome.result) for name, outcome in controller.tick(config, trigger="schedule", now=moment)] == [
        ("docs", "OK"),
    ]


@pytest.mark.parametrize(("name", "delay"), [("pulls", 15), ("docs", 30), ("health", 30)])
def test_failed_retries_wait_and_stop_after_three_attempts(config, conn, monkeypatch, name, delay):
    hand.create_project(conn, "MANUAL", "Invented")
    enable_feeds(conn, name)
    opening = WED.replace(hour=8)
    first_end = opening + timedelta(minutes=4)
    finished_run(conn, name.upper(), "FAILED", opening, end=first_end)

    def fail(conn, config, name, trigger, project_key, source_key, now, *args, **kwargs):
        run_id = finished_run(conn, name, "FAILED", now)
        return controller.Outcome(run_id, "FAILED")

    monkeypatch.setattr(controller, "_run", fail)
    second = first_end + timedelta(minutes=delay)
    third = second + timedelta(minutes=delay)
    for moment in (second, third):
        assert list(controller.tick(config, trigger="schedule", now=moment - timedelta(seconds=1))) == []
        assert dict(controller.tick(config, trigger="schedule", now=moment))[name].result == "FAILED"
    assert list(controller.tick(config, trigger="schedule", now=third + timedelta(hours=1))) == []
    assert dict(controller.tick(config, trigger="schedule", now=opening + timedelta(days=1)))[name].result == "FAILED"


@pytest.mark.parametrize("result", ["OK", "PARTIAL"])
def test_completed_issues_run_resets_the_local_day_failure_count(conn, result):
    tz = ZoneInfo("Asia/Jakarta")
    opening = WED.astimezone(tz).replace(hour=8, minute=0)
    for minutes in (0, 15, 30):
        finished_run(conn, "ISSUES", "FAILED", opening + timedelta(minutes=minutes))
    assert not controller._due(conn, "ISSUES", opening + timedelta(hours=1), tz)
    completed = opening + timedelta(hours=1)
    finished_run(conn, "ISSUES", result, completed)
    assert not controller._due(conn, "ISSUES", completed + timedelta(minutes=14), tz)
    assert controller._due(conn, "ISSUES", completed + timedelta(minutes=15), tz)
    for minutes in (15, 30):
        finished_run(conn, "ISSUES", "FAILED", completed + timedelta(minutes=minutes))
    assert controller._due(conn, "ISSUES", completed + timedelta(minutes=45), tz)
    finished_run(conn, "ISSUES", "FAILED", completed + timedelta(minutes=45))
    assert not controller._due(conn, "ISSUES", completed + timedelta(hours=2), tz)


def test_prose_daily_budget_uses_local_day_and_all_prose_runs(config, conn, client):
    hand.create_project(conn, "MANUAL", "Invented")
    enable_feeds(conn, "prose")
    hand.set_setting(conn, "time_zone", "Asia/Jakarta")
    opening = WED - timedelta(hours=1)  # 08:00 local
    client.app.state.now = lambda: opening
    finished_run(conn, "PROSE", "PARTIAL", opening - timedelta(hours=7), cost=2.50)
    finished_run(conn, "PROSE", "FAILED", opening - timedelta(hours=6), cost=2.50, scope="MANUAL")
    assert list(controller.tick(config, trigger="schedule", now=opening)) == []
    page = client.get("/settings/schedules").text
    assert 'name="prose_daily_budget_usd"' in page and 'value="5.00"' in page
    assert "daily limit reached" in page
    assert "Run started" in post(client, "/feeds/prose/run").text
    assert controller.feed(config, "prose", trigger="hand", now=opening).result == "OK"
    tomorrow = opening + timedelta(days=1)
    client.app.state.now = lambda: tomorrow
    assert "daily limit reached" not in client.get("/settings/schedules").text
    assert dict(controller.tick(config, trigger="schedule", now=tomorrow))["prose"].result == "OK"


def test_prose_daily_budget_can_be_edited_and_validated(client, conn):
    hand.set_setting(conn, "schedule_enabled", "1")
    form = {f"feed.{name}.{key}": value for name, defaults in schedule.DEFAULTS.items() for key, value in defaults.items()}
    form["work_hours"] = schedule.WORK_HOURS
    for invalid in ("0", "5.001", "NaN", "100.01"):
        assert "Enter a daily prose budget" in post(client, "/settings/schedules", dict(form, prose_daily_budget_usd=invalid)).text
        assert hand.get_setting(conn, "prose_daily_budget_usd") is None
    assert "Schedules saved." in post(client, "/settings/schedules", dict(form, prose_daily_budget_usd="6.50")).text
    assert hand.get_setting(conn, "prose_daily_budget_usd") == "6.50"


@pytest.mark.parametrize("entry_point", ["tick", "feed"])
def test_start_recovers_all_interrupted_runs_except_held_locks(config, conn, entry_point):
    hand.set_setting(conn, "schedule_enabled", "1")
    moment = SAT.replace(hour=9)
    stale = [records.start_run(conn, "HAND", "", name == "BASELINE", WED, feed=name) for name in ("PROSE", "BASELINE")]
    live = records.start_run(conn, "HAND", "", False, WED, feed="ISSUES")
    with exclusive(config.data_dir / "locks" / "issues.lock", "live reader"):
        if entry_point == "tick":
            assert list(controller.tick(config, trigger="schedule", now=moment))[0][1].result == "SKIPPED"
        else:
            assert controller.feed(config, "docs", trigger="hand", now=moment).result == "SKIPPED"
        assert views.run_record(conn, live)["result"] == "RUNNING"
    for run_id in stale:
        row = views.run_record(conn, run_id)
        assert row["result"] == "FAILED"
        assert row["error"] == "The previous process ended before publication"
        assert row["ended_at"] == records.stamp(moment)


def test_partial_feed_has_warning_and_problem_count_without_counting_as_failed(client, conn):
    hand.set_setting(conn, "schedule_enabled", "1")
    finished_run(conn, "DOCS", "OK", NOW - timedelta(minutes=10))
    partial = finished_run(conn, "DOCS", "PARTIAL", NOW)
    problem = "A source could not be read"
    records.add_problem(conn, run_id=partial, stage="ST-1", reason=problem)
    assert "Up to date · 09:00" in client.get("/").text
    finished_run(conn, "PULLS", "FAILED", NOW - timedelta(minutes=5))
    page = client.get("/settings/schedules").text
    assert "1 feed failed" in page
    feed_row = next(row for row in page.split("</tr>") if f'href="/runs/{partial}"' in row)
    assert 'class="chip warn"' in feed_row and "▲</i>PARTIAL" in feed_row
    assert "1 problem" in feed_row and problem not in feed_row
    assert problem in client.get(f"/runs/{partial}").text


def stable(conn, table, snap):
    return [{k: v for k, v in row.items() if k not in ("id", "snapshot_id")} for row in rows(conn, table, snap)]


def setup_linked(conn, monkeypatch):
    pid = hand.create_project(conn, "DEMO", "Demo project")
    sid = hand.add_source(conn, pid, "/invented/local", key="demo")
    conn.execute("UPDATE source SET github_repo = 'example-fixtures/demo' WHERE id = ?", (sid,))
    mapping = {"columns": {"key": "WBS No", "title": "Task", "gate": "Milestone", "owner": "Owner",
                           "start": "Start", "finish": "Finish", "status": "Status", "depends_on": "Depends on"},
               "date_format": "YYYY-MM-DD", "status": {"In progress": "IN_PROGRESS", "Not started": "NOT_STARTED", "Done": "DONE"}}
    hand.set_reading(conn, pid, wbs_source=str(sid), wbs_path="plan/wbs.csv", wbs_mapping=json.dumps(mapping),
                     dashboard_source=str(sid), dashboard_path="aidlc-docs/construction/dashboard/dashboard-state.json")
    gid = hand.create_gate(conn, pid, "G1", "Pilot", "2026-12-18")
    accepted = hand.create_item(conn, gid, "Pilot list agreed")
    hand.set_item_state(conn, accepted, "MET")
    item = hand.create_item(conn, gid, "PR merged")
    hand.add_link(conn, item, "PR", "12")
    mock = {"commit": "first", "wbs": WBS, "state": STATE, "issue": "Original issue",
            "paths": [], "seen_etag": [], "git_calls": [], "checks": [], "pulls": saved_pulls()}
    for entry in mock["pulls"]:
        entry["pr"]["html_url"] = f"https://github.com/example-fixtures/demo/pull/{entry['pr']['number']}"

    def export(mirror, sha, dest, paths):
        mock["git_calls"].append("export")
        contents = {**aidlc_files(), "plan/wbs.csv": mock["wbs"], "aidlc-docs/aidlc-state.md": mock["state"]}
        write(dest, {path: contents[path] for path in contents
                     if any(path == wanted or path.startswith(wanted + "/") for wanted in paths)})

    monkeypatch.setattr(controller.git, "ensure_mirror", lambda *a, **kw: mock["git_calls"].append("fetch"))
    monkeypatch.setattr(controller.git, "default_branch", lambda path: "main")
    monkeypatch.setattr(controller.git, "branch_exists", lambda *a: True)
    monkeypatch.setattr(controller.git, "head", lambda *a: (mock["commit"], "2026-11-25T01:00:00Z"))
    monkeypatch.setattr(controller.git, "export", export)
    monkeypatch.setattr(controller.git, "run_git", lambda *a, **kw: b"aidlc-docs/aidlc-state.md\0plan/wbs.csv\0")
    monkeypatch.setattr(controller, "read_token", lambda path: "invented-value")

    def handler(request):
        assert request.method == "GET"
        path = request.url.path
        mock["paths"].append(path)
        if answer := mock.get("github_answers", {}).get(path):
            body, etag, *status = answer
            mock.setdefault("requests", []).append((path, dict(request.url.params), request.headers.get("if-none-match")))
            if etag and request.headers.get("if-none-match") == etag:
                return httpx.Response(304)
            return httpx.Response(status[0] if status else 200, json=body, headers={"etag": etag} if etag else {})
        for entry in mock["pulls"]:
            number = entry["pr"]["number"]
            if path.endswith(f"/pulls/{number}"):
                return httpx.Response(200, json={**entry["pr"], "mergeable": True, "mergeable_state": "clean"})
            if path.endswith(f"/pulls/{number}/reviews"):
                return httpx.Response(200, json=entry["reviews"], headers={"etag": '"reviews"'}) if not request.headers.get(
                    "if-none-match") else _unchanged(request)
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[entry["pr"] for entry in mock["pulls"]
                                              if entry["pr"]["state"] == request.url.params["state"]])
        if path.endswith("/issues"):
            return httpx.Response(200, json=[{"number": 1, "title": mock["issue"], "state": "open", "comments": 0,
                                             "html_url": "https://github.com/example-fixtures/demo/issues/1",
                                             "updated_at": "2026-11-25T02:01:00Z"}])
        if path.endswith("/timeline"):
            return httpx.Response(200, json=[])
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": mock["checks"]})
        if path.endswith("/status"):
            return httpx.Response(200, json={"statuses": []})
        raise AssertionError(path)

    def _unchanged(request):
        mock["seen_etag"].append(request.headers["if-none-match"])
        return httpx.Response(304)

    def factory(token, log):
        return ReadOnlyGitHub(token, log=log, transport=httpx.MockTransport(handler))

    return mock, factory, pid, gid


def test_feeds_own_their_rows_and_prose_reads_only_new_inputs(config, conn, monkeypatch):
    mock, factory, _, gid = setup_linked(conn, monkeypatch)
    baseline = controller.run(config, project_key="DEMO", source_key="demo", now=WED,
                              github_factory=factory, model_call=model_answer)
    assert baseline.result == "OK", baseline

    def run_feed(name, minutes, expected_model=()):
        calls = []
        def invoke(prompt, schema, **kwargs):
            from pmd.model import judge
            calls.append("judge" if schema == judge.SCHEMA else "read")
            return model_answer(prompt, schema, **kwargs)

        outcome = controller.feed(config, name, trigger="hand", now=WED + timedelta(minutes=minutes),
                                  github_factory=factory, model_call=invoke)
        assert outcome.result == "OK", outcome
        assert calls == list(expected_model)
        assert views.run_record(conn, outcome.run_id)["feed"] == name.upper()
        return outcome.snapshot_id

    original = baseline.snapshot_id
    assert {f["read_by"] for f in rows(conn, "fact", original)} == {"PROGRAM", "MODEL"}
    mock["paths"].clear()
    mock["git_calls"].clear()
    mock["pulls"][0]["pr"].update(state="closed", merged_at="2026-11-25T02:01:00Z", updated_at="2026-11-25T02:01:00Z")
    pulls = run_feed("pulls", 15)
    assert not mock["git_calls"]
    assert not any(path.endswith("/issues") for path in mock["paths"])
    assert next(r for r in rows(conn, "pr_state", pulls) if r["number"] == 12)["state"] == "MERGED"
    assert {r["number"] for r in rows(conn, "pr_state", pulls)} == {9, 12, 13}
    assert all(r["subject_key"] != "12" for r in rows(conn, "blocker", pulls) if r["subject_type"] == "PR")
    for table in ("issue_state", "task_state", "unit_state", "unit_stage_state", "model_source"):
        assert stable(conn, table, pulls) == stable(conn, table, original)
    assert views.health_proposals(conn, pulls)[gid]["produced_by"] == "MODEL"

    mock["issue"] = "Changed issue"
    mock["paths"].clear()
    issues = run_feed("issues", 30)
    assert mock["paths"] == ["/repos/example-fixtures/demo/issues"]
    assert rows(conn, "issue_state", issues)[0]["title"] == "Changed issue"
    for table in ("pr_state", "review_state", "unit_state", "task_state", "item_state", "blocker", "unmatched_name", "model_source"):
        assert stable(conn, table, issues) == stable(conn, table, pulls)
    assert all(views.fact(conn, fact)["snapshot_id"] == issues
               for reason in json.loads(views.health_proposals(conn, issues)[gid]["reasons"]) for fact in reason["facts"])

    mock["paths"].clear()
    mock["commit"] = "second"
    mock["wbs"] = mock["wbs"].replace("In progress", "Done")
    mock["state"] += "\nA new release decision was recorded."
    docs = run_feed("docs", 60)
    assert not mock["paths"]
    assert rows(conn, "task_state", docs)[0]["status"] == "DONE"
    assert stable(conn, "pr_state", docs) == stable(conn, "pr_state", pulls)
    assert stable(conn, "issue_state", docs) == stable(conn, "issue_state", issues)
    git_calls = mock["git_calls"][:]
    docs = run_feed("docs", 65)
    assert mock["git_calls"] == [*git_calls, "fetch"]
    prose = run_feed("prose", 120, ("read",))
    assert stable(conn, "pr_state", prose) == stable(conn, "pr_state", docs)
    assert stable(conn, "task_state", prose) == stable(conn, "task_state", docs)
    again = run_feed("prose", 240)
    assert stable(conn, "model_source", again) == stable(conn, "model_source", prose)
    health = run_feed("health", 250, ("judge",))
    for table in ("pr_state", "issue_state", "blocker", "item_state", "unmatched_name"):
        assert stable(conn, table, health) == stable(conn, table, again)
    daily = run_feed("digest", 300)
    assert views.current_snapshot(conn)["daily"] == 1
    assert views.digest(conn)["snapshot_id"] == daily
    assert (config.data_dir / "digests" / f"{WED.date()}.txt").is_file()
    for table in ("pr_state", "issue_state", "task_state", "blocker", "item_state"):
        assert stable(conn, table, daily) == stable(conn, table, health)
    run_feed("pulls", 310)
    assert mock["seen_etag"]


def test_interleaving_publishes_from_newest_snapshot(config, conn, monkeypatch):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    first = controller.run(config, now=WED, github_factory=factory)
    assert first.result == "OK"
    mock["issue"] = "Concurrent change"
    mock["pulls"][0]["pr"]["title"] = "Updated pull"
    original = controller._fetch

    def interleave(conn, config, run_id, name, *args):
        fetched = original(conn, config, run_id, name, *args)
        if name == "PULLS":
            other = controller.feed(config, "issues", trigger="hand", github_factory=factory, now=WED + timedelta(minutes=16))
            assert other.result == "OK"
        return fetched

    monkeypatch.setattr(controller, "_fetch", interleave)
    last = controller.feed(config, "pulls", trigger="hand", github_factory=factory, now=WED + timedelta(minutes=15))
    assert last.result == "OK"
    assert views.current_snapshot(conn)["id"] == last.snapshot_id
    assert rows(conn, "issue_state", last.snapshot_id)[0]["title"] == "Concurrent change"
    assert next(r for r in rows(conn, "pr_state", last.snapshot_id) if r["number"] == 12)["title"] == "Updated pull"


def test_tick_skips_busy_feed_and_records_feed_status(config, conn):
    hand.create_project(conn, "MANUAL", "Invented")
    hand.set_setting(conn, "schedule_enabled", "1")
    hand.set_setting(conn, "feed.issues.enabled", "0")
    with exclusive(config.data_dir / "locks" / "pulls.lock", "another tick"):
        outputs = list(controller.tick(config, trigger="hand", now=SAT))
    assert [(name, out.result) for name, out in outputs] == [("pulls", "SKIPPED"), ("issues", "OK")]
    assert "in progress" in outputs[0][1].message
    status = views.feed_status(conn)
    assert status["issues"]["settings"]["enabled"] == "0"
    assert status["issues"]["last_success"]["id"] == outputs[1][1].run_id
    assert not status["issues"]["running"]
    running = records.start_run(conn, "HAND", "", False, WED, feed="PULLS")
    assert views.feed_status(conn)["pulls"]["running"]
    assert [(r["id"], r["feed"]) for r in views.feed_history(conn, 1)] == [(running, "PULLS")]
    outputs = list(controller.tick(config, trigger="schedule", now=WED.replace(hour=8)))
    assert [name for name, _ in outputs] == ["docs", "prose", "health", "digest"]


def test_retention_prunes_old_intraday_snapshots(config, conn):
    hand.create_project(conn, "MANUAL", "Invented")
    old = WED - timedelta(days=7)
    intraday = controller.feed(config, "issues", trigger="hand", now=old)
    daily = controller.feed(config, "digest", trigger="hand", now=old)
    recent = controller.feed(config, "issues", trigger="hand", now=WED - timedelta(days=1))
    newest = controller.feed(config, "pulls", trigger="hand", now=WED)
    assert views.kept_snapshot(conn, intraday.run_id) is None
    assert views.kept_snapshot(conn, daily.run_id)["daily"] == 1
    assert views.kept_snapshot(conn, recent.run_id)
    assert views.current_snapshot(conn)["id"] == newest.snapshot_id


def test_cli_parses_baseline_feeds_tick_and_compatibility_run(config, conn, tmp_path, capsys):
    settings = tmp_path / "config.toml"
    settings.write_text(f'data_dir = "{config.data_dir}"\n')
    prefix = ["--config", str(settings)]
    assert main([*prefix, "tick", "--trigger", "schedule"]) == 0
    assert capsys.readouterr().out == "SKIPPED: run - Scheduled reads are off\n"
    assert main([*prefix, "tick", "--trigger", "hand"]) == 0
    assert "no project is active" in capsys.readouterr().out
    hand.create_project(conn, "DEMO", "Invented")
    assert main([*prefix, "baseline", "--project", "DEMO"]) == 0
    assert main([*prefix, "baseline", "--project", "DEMO", "--source", "missing"]) == 1
    assert main([*prefix, "feed", "docs", "--trigger", "hand", "--project", "DEMO"]) == 0
    assert main([*prefix, "run"]) == 0
    assert [r["feed"] for r in views.feed_history(conn)] == ["BASELINE", "DOCS", "BASELINE"]
    assert main([*prefix, "refresh", "--project", "DEMO"]) == 0
    parents = [r for r in views.feed_history(conn) if r["feed"] == "TICK"]
    assert [(parent["scope"], parent["trigger"], parent["result"]) for parent in parents] == [("DEMO", "HAND", "OK")]
    with exclusive(config.data_dir / "locks" / "issues.lock", "live reader"):
        assert main([*prefix, "refresh"]) == 1
    assert "A run or onboarding is in progress (live reader" in capsys.readouterr().out
    assert len([r for r in views.feed_history(conn) if r["feed"] == "TICK"]) == 1


def test_web_actions_use_the_existing_guard(config, conn):
    from fastapi.testclient import TestClient

    from pmd.web.app import create_app

    hand.create_project(conn, "DEMO", "Invented")
    spawned = []
    with TestClient(create_app(config, spawn=spawned.append), base_url="http://testserver") as client:
        assert client.post("/feeds/docs/run").status_code == 403
        assert post(client, "/feeds/unknown/run").status_code == 404
        assert post(client, "/run").status_code == 200
        assert post(client, "/feeds/docs/run").status_code == 200
        assert post(client, "/p/DEMO/baseline").status_code == 200
        records.start_run(conn, "HAND", "", False, WED, feed="HEALTH")
        assert "A run or onboarding is in progress" in post(client, "/feeds/docs/run").text
    assert spawned == [["tick", "--trigger", "hand"], ["feed", "docs", "--trigger", "hand"],
                       ["baseline", "--project", "DEMO"]]


def test_failed_feed_marks_only_its_source_rows_unread(config, conn, monkeypatch):
    _, factory, _, gid = setup_linked(conn, monkeypatch)
    baseline = controller.run(config, now=WED, github_factory=factory)
    assert baseline.result == "OK"
    monkeypatch.setattr(controller, "read_token", lambda path: None)
    failure = controller.feed(config, "pulls", trigger="hand", now=WED + timedelta(minutes=15))
    assert failure.result == "PARTIAL"
    assert all(row["carried_over"] for row in rows(conn, "pr_state", failure.snapshot_id))
    assert stable(conn, "issue_state", baseline.snapshot_id) == stable(conn, "issue_state", failure.snapshot_id)
    assert stable(conn, "task_state", baseline.snapshot_id) == stable(conn, "task_state", failure.snapshot_id)
    assert views.health_proposals(conn, failure.snapshot_id)[gid]["floor_rule"] == "R-J5"
    assert not views.pull_sources(conn, failure.snapshot_id)[0]["refreshed"]

    monkeypatch.setattr(controller, "read_token", lambda path: "invented-value")
    recovered = controller.feed(config, "pulls", trigger="hand", now=WED + timedelta(minutes=30), github_factory=factory)
    assert recovered.result == "OK"
    assert not any(row["carried_over"] for row in rows(conn, "pr_state", recovered.snapshot_id))
    assert views.pull_sources(conn, recovered.snapshot_id)[0]["refreshed"]


def test_prose_keeps_separate_cursors_for_pulls_and_issues(config, conn, monkeypatch):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    assert controller.run(config, now=WED, github_factory=factory).result == "OK"
    mock["pulls"][0]["pr"].update(title="New text in a pull", updated_at="2026-11-25T02:01:00Z")
    mock["issue"] = "New text in an issue"
    models = []

    def record_input(prompt, schema, **kw):
        # Another feed can publish while the model is answering.
        with exclusive(config.data_dir / "locks" / "snapshot.lock", "verify model lock"):
            models.append(prompt)
        return model_answer(prompt, schema, **kw)

    def run_feed(name, minutes):
        out = controller.feed(config, name, trigger="hand", now=WED + timedelta(minutes=minutes),
                              github_factory=factory, model_call=record_input)
        assert out.result == "OK"

    run_feed("pulls", 15)
    run_feed("prose", 20)
    assert "New text in a pull" in models[-1]
    assert "New text in an issue" not in models[-1]
    run_feed("issues", 30)
    run_feed("prose", 40)
    assert "New text in an issue" in models[-1]
    assert "New text in a pull" not in models[-1]
    run_feed("prose", 50)
    mock["pulls"][0]["pr"]["updated_at"] = "2026-11-25T02:45:00Z"
    run_feed("pulls", 60)
    run_feed("prose", 65)
    assert len(models) == 2


def test_migration_marks_existing_digest_snapshots_daily():
    from contextlib import closing
    from importlib.resources import files

    from pmd.data import db

    with closing(db.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
        migrations = sorted(files("pmd.data.migrations").iterdir(), key=lambda path: path.name)
        for migration in migrations:
            if migration.name.endswith(".sql") and migration.name < "0007":
                conn.executescript(migration.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_version VALUES (?)", (int(migration.name[:4]),))
        conn.execute("INSERT INTO run(trigger, started_at) VALUES ('HAND', ?), ('SCHEDULE', ?)",
                     (records.stamp(WED), records.stamp(WED)))
        conn.execute("INSERT INTO snapshot(run_id, created_at) VALUES (1, ?), (2, ?)",
                     (records.stamp(WED), records.stamp(WED)))
        conn.execute("INSERT INTO digest(snapshot_id, day, text, cards) VALUES (2, ?, 'Invented', '[]')",
                     (WED.date().isoformat(),))
        assert db.migrate(conn) == [7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20]
        assert [r[0] for r in conn.execute("SELECT feed FROM run ORDER BY id")] == ["BASELINE", "BASELINE"]
        assert [r[0] for r in conn.execute("SELECT daily FROM snapshot ORDER BY id")] == [0, 1]


@pytest.mark.parametrize("existing", [None, "1"])
def test_schedule_migration_defaults_to_off_and_preserves_existing_value(conn, existing):
    from pmd.data import db

    conn.execute("DELETE FROM schema_version WHERE version = 19")
    conn.execute("DELETE FROM setting WHERE key = 'schedule_enabled'")
    if existing is not None:
        hand.set_setting(conn, "schedule_enabled", existing)
    assert db.migrate(conn) == [19]
    assert hand.get_setting(conn, "schedule_enabled") == (existing or "0")


@pytest.mark.parametrize(("feed", "table"), [("pulls", "pr_state"), ("issues", "issue_state")])
def test_pm_feed_publishes_snapshot_without_driving_my_work(config, conn, monkeypatch, feed, table):
    from pmd.work import loop

    mock, factory, pid, _ = setup_linked(conn, monkeypatch)
    hand.set_setting(conn, "work_login", "rani-p")
    source = hand.list_sources(conn, pid)[0]["id"]
    hand.save_source_agent(conn, source, {"mode": "AUTO", "confirm": "1"})
    prefix = "/repos/example-fixtures/demo"
    mock["github_answers"] = {
        f"{prefix}/issues": ([dict(number=1, title="Assigned fixture", state="open",
                                  assignees=[{"login": "rani-p"}])], None),
    }

    def unexpected_tick(*args, **kwargs):
        pytest.fail("The PM feed called the agent")

    monkeypatch.setattr(loop, "run_tick", unexpected_tick)
    result = controller.feed(config, feed, trigger="hand", now=WED, github_factory=factory)
    assert result.result == "OK"
    assert rows(conn, table, result.snapshot_id)
    for work_table in ("work_item", "work_link", "work_request", "agent_action"):
        assert not conn.execute(f"SELECT 1 FROM {work_table}").fetchone()
    assert not any(path.endswith(("/comments", "/sub_issues", "/issues/1/timeline")) for path in mock["paths"])


def test_digest_uses_pull_readiness_from_the_snapshot_it_freezes(config, conn, client, monkeypatch):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    assert controller.run(config, now=WED, github_factory=factory).result == "OK"
    pull = mock["pulls"][0]
    pull["pr"].update(title="Ready for the pilot", requested_reviewers=[])
    pull["reviews"] = [{"user": {"login": "reviewer"}, "state": "APPROVED", "commit_id": pull["pr"]["head"]["sha"]}]
    mock["checks"] = [{"status": "completed", "conclusion": "success"}]
    assert controller.feed(config, "pulls", trigger="hand", now=WED + timedelta(minutes=15), github_factory=factory).result == "OK"
    assert controller.feed(config, "issues", trigger="hand", now=WED + timedelta(minutes=30), github_factory=factory).result == "OK"

    result = controller.feed(config, "digest", trigger="schedule", now=WED + timedelta(minutes=45))
    assert result.result == "OK"
    assert "Ready to merge · example-fixtures/demo#12 · Ready for the pilot" in client.get(f"/changes/{WED.date()}").text


def test_hand_digest_refreshes_the_day_without_replacing_the_saved_digest(config, conn, monkeypatch):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    yesterday = WED - timedelta(days=1)
    assert controller.run(config, now=yesterday, github_factory=factory).result == "OK"
    assert controller.feed(config, "digest", trigger="schedule", now=yesterday).result == "OK"

    mock["issue"] = "Morning issue change"
    assert controller.feed(config, "issues", trigger="hand", now=WED, github_factory=factory).result == "OK"
    first = controller.feed(config, "digest", trigger="hand", now=WED)
    assert first.result == "OK"
    saved = dict(views.digest(conn))
    assert saved["snapshot_id"] == first.snapshot_id
    file = config.data_dir / "digests" / f"{WED.date()}.txt"
    assert file.read_text() == saved["text"]
    assert controller.feed(config, "digest", trigger="schedule", now=WED).result == "SKIPPED"

    mock["pulls"][0]["pr"]["title"] = "Later pull change"
    later = WED + timedelta(hours=1)
    assert controller.feed(config, "pulls", trigger="hand", now=later, github_factory=factory).result == "OK"
    refreshed = controller.feed(config, "digest", trigger="hand", now=later)
    assert refreshed.result == "OK"
    assert views.current_snapshot(conn)["id"] == refreshed.snapshot_id
    assert views.current_snapshot(conn)["daily"] == 0
    changes = {(row["grp"], json.loads(row["new"])["title"]) for row in views.changes(conn, refreshed.snapshot_id)
               if row["grp"] in ("pr_state", "issue_state") and row["change"] == "CHANGED"}
    assert changes == {("issue_state", "Morning issue change"), ("pr_state", "Later pull change")}
    assert dict(views.digest(conn)) == saved
    assert file.read_text() == saved["text"]


def test_scoped_digest_leaves_the_all_project_tick_due(config, conn):
    hand.set_setting(conn, "schedule_enabled", "1")
    hand.create_project(conn, "FIRST", "Invented first project")
    hand.create_project(conn, "SECOND", "Invented second project")
    morning = WED.replace(hour=7)
    scoped = controller.feed(config, "digest", trigger="hand", project_key="FIRST", now=morning)
    assert scoped.result == "OK"
    outcomes = dict(controller.tick(config, trigger="schedule", now=morning))
    assert outcomes["digest"].result == "OK"
    assert views.run_record(conn, outcomes["digest"].run_id)["scope"] == ""
    assert views.digest(conn)["snapshot_id"] == scoped.snapshot_id
