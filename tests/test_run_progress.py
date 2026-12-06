from contextlib import closing
from datetime import timedelta

from pmd.data import db, hand, run, views
from pmd.run import controller
from pmd.run.progress import Progress
from pmd.sources.github import PULL_STEPS, fetch_pulls

from .conftest import NOW
from .test_feeds import finished_run, setup_linked
from .test_run import WED


def test_progress_is_throttled_and_commits_outside_the_main_transaction(config, conn):
    run_id = run.start_run(conn, "HAND", "", False, NOW, feed="PULLS")
    tick = 0.0
    progress = Progress(config.db_path, run_id, ("Listing", "Reading", "Publishing"), clock=lambda: tick)
    assert not conn.in_transaction
    conn.execute("BEGIN")
    try:
        assert views.run_record(conn, run_id)["progress_step"] == ""
        progress.step("Listing", 4)
        assert conn.in_transaction
        assert views.run_record(conn, run_id)["progress_step"] == ""
        with closing(db.connect(config.db_path)) as other:
            assert views.run_record(other, run_id)["progress_step"] == "Listing"
            progress.advance()
            tick = 0.99
            progress.advance()
            assert views.run_record(other, run_id)["progress_done"] == 0
            tick = 1.0
            progress.advance()
            assert views.run_record(other, run_id)["progress_done"] == 3
            tick = 1.2
            progress.advance()
            assert views.run_record(other, run_id)["progress_done"] == 3
            progress.step("Reading")
            listing, reading, publishing = views.run_steps(other, run_id)
            assert (listing["state"], listing["done"], listing["total"]) == ("DONE", 4, 4)
            assert listing["started_at"] and listing["ended_at"]
            assert reading["state"] == "RUNNING" and publishing["state"] == "PENDING"
            progress.finish_step("FAILED")
    finally:
        conn.rollback()
    assert not conn.in_transaction
    run.end_run(conn, run_id, "FAILED")
    assert [step["state"] for step in views.run_steps(conn, run_id)] == ["DONE", "FAILED", "SKIPPED"]


def test_interrupted_run_closes_running_and_pending_steps(config, conn):
    run_id = run.start_run(conn, "HAND", "", False, NOW, feed="PULLS")
    progress = Progress(config.db_path, run_id, ("Listing", "Reading", "Publishing"))
    progress.step("Listing")
    progress.step("Reading", 10)
    controller._recover_interrupted_runs(conn, config, NOW + timedelta(minutes=5))
    recovered = views.run_record(conn, run_id)
    assert recovered["result"] == "FAILED"
    steps = views.run_steps(conn, run_id)
    assert [step["state"] for step in steps] == ["DONE", "FAILED", "SKIPPED"]
    assert steps[1]["ended_at"] == steps[2]["ended_at"] == recovered["ended_at"]


def test_saved_pulls_report_listing_pages_and_pull_totals(conn, monkeypatch, tmp_path):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    calls = []
    with closing(factory(None, lambda *_: None)) as gh:
        result = fetch_pulls(gh, "example-fixtures/demo", tmp_path / "saved", since=None, now=WED,
                             progress=lambda *event: calls.append(event))
    listing, reading = PULL_STEPS
    total = len(mock["pulls"])
    assert result == {"pulls": total, "unread_checks": 0}
    assert calls == [(listing, page, None) for page in range(3)] + [(reading, done, total) for done in range(total + 1)]


def test_pulls_feed_finishes_all_steps(config, conn, monkeypatch):
    mock, factory, _, _ = setup_linked(conn, monkeypatch)
    result = controller.feed(config, "pulls", trigger="hand", now=WED, github_factory=factory)
    assert result.result == "OK"
    steps = views.run_steps(conn, result.run_id)
    assert [step["label"] for step in steps] == [*PULL_STEPS, "Publishing"]
    assert all(step["state"] == "DONE" and step["started_at"] and step["ended_at"] for step in steps)
    assert steps[1]["done"] == steps[1]["total"] == len(mock["pulls"])


def test_baseline_progress_names_project_and_counts_model_batches(config, conn, monkeypatch):
    _, factory, _, _ = setup_linked(conn, monkeypatch)
    outcome = controller.run(config, project_key="DEMO", now=WED, github_factory=factory)
    assert outcome.result == "OK"
    steps = views.run_steps(conn, outcome.run_id)
    assert [step["label"] for step in steps] == [
        *[f"DEMO / demo · {label}" for label in (*controller.DOC_STEPS, *PULL_STEPS, "Listing issues", "Reading issues")],
        "DEMO · Reading with the model", "DEMO · Assessing gate health", "Publishing",
    ]
    reading = steps[-3]
    assert reading["done"] == reading["total"] == conn.execute(
        "SELECT count(*) FROM model_read WHERE run_id = ? AND stage = 'ST-4'", (outcome.run_id,),
    ).fetchone()[0] > 0
    assert all(step["state"] == "DONE" for step in steps)


def test_refresh_shows_the_active_child_and_finished_feed_steps(client, config, conn, monkeypatch):
    _, factory, _, _ = setup_linked(conn, monkeypatch)
    hand.create_project(conn, "OTHER", "Other project")
    observed = []

    def fetch_with_observer(*args, progress, **kwargs):
        def report(label, done, total):
            progress(label, done, total)
            if label == PULL_STEPS[1] and done == 0:
                observed.append(client.get("/activity.json").json())

        return fetch_pulls(*args, **kwargs, progress=report)

    monkeypatch.setattr(controller, "fetch_pulls", fetch_with_observer)
    outcomes = dict(controller.refresh(config, project_key="DEMO", now=NOW, github_factory=factory))
    assert [(feed, outcome.result) for feed, outcome in outcomes.items()] == [
        ("docs", "OK"), ("pulls", "OK"), ("issues", "OK"), ("health", "OK"),
    ]
    tick, pulls = observed[0]["running"]
    assert (tick["feed"], pulls["feed"], pulls["parent_run_id"]) == ("TICK", "PULLS", tick["id"])
    assert tick["step"] == pulls["step"] == PULL_STEPS[1]
    assert tick["total"] == pulls["total"] > 0
    assert (tick["trigger"], tick["scope"]) == ("HAND", "DEMO")
    for feed, outcome in outcomes.items():
        child = views.run_record(conn, outcome.run_id)
        assert (child["feed"], child["scope"], child["trigger"], child["parent_run_id"]) == (
            feed.upper(), "DEMO", "HAND", tick["id"],
        )
    labels = ("Documents and WBS", "Pull requests", "Issues", "Gate health")
    assert [(step["label"], step["state"]) for step in views.run_steps(conn, tick["id"])] == [(label, "DONE") for label in labels]
    detail = client.get(f"/runs/{tick['id']}").text
    for label, outcome in zip(labels, outcomes.values(), strict=True):
        assert f'data-step-link href="/runs/{outcome.run_id}">{label}</a>' in detail


def test_activity_endpoint_with_history_and_concurrent_reads(client, config, conn, monkeypatch):
    def snapshot_read(*args):
        raise AssertionError("Activity should never read a snapshot")

    monkeypatch.setattr(views, "current_snapshot", snapshot_read)
    empty = client.get("/activity.json")
    assert empty.status_code == 200 and empty.headers["cache-control"] == "no-store"
    assert empty.json()["running"] == [] and empty.json()["latest_finished"] is None

    for idx, seconds in enumerate((1000, 480, 600, 240, 360, 120)):
        end = NOW - timedelta(days=7 - idx)
        finished_run(conn, "PULLS", "OK", end - timedelta(seconds=seconds), end=end, scope="DEMO")
    newest = finished_run(conn, "PULLS", "PARTIAL", NOW - timedelta(hours=1), end=NOW - timedelta(minutes=30))
    pull_id = run.start_run(conn, "HAND", "DEMO", False, NOW - timedelta(minutes=3), feed="PULLS")
    progress = Progress(config.db_path, pull_id)
    progress.step(PULL_STEPS[1], 194)
    progress.advance(120)
    progress.finish_step()
    one = client.get("/activity.json").json()
    assert one["latest_finished"]["id"] == newest and one["latest_finished"]["result"] == "PARTIAL"
    assert len(one["running"]) == 1
    read = one["running"][0]
    assert (read["id"], read["feed"], read["trigger"], read["scope"]) == (pull_id, "PULLS", "HAND", "DEMO")
    assert (read["step"], read["done"], read["total"], read["percent"]) == (PULL_STEPS[1], 120, 194, 61)
    assert (read["elapsed_seconds"], read["seconds_left"]) == (180, 180)

    issue_id = run.start_run(conn, "SCHEDULE", "", False, NOW, feed="ISSUES")
    Progress(config.db_path, issue_id).step("Listing issues")
    two = client.get("/activity.json").json()["running"]
    assert [r["id"] for r in two] == [pull_id, issue_id]
    assert two[1]["percent"] is None and two[1]["seconds_left"] is None


def test_running_schedule_work_and_run_pages_render_progress(client, config, conn):
    hand.create_project(conn, "DEMO", "Invented project")
    end = NOW - timedelta(hours=1)
    finished_run(conn, "PULLS", "OK", end - timedelta(minutes=6), end=end)
    run_id = run.start_run(conn, "HAND", "", False, NOW - timedelta(minutes=3), feed="PULLS")
    tick = 0
    progress = Progress(config.db_path, run_id, (*PULL_STEPS, "Publishing"), clock=lambda: tick)
    progress.step(PULL_STEPS[0])
    progress.step(PULL_STEPS[1], 194)
    tick = 1
    progress.advance(120)

    schedules = client.get("/settings/schedules").text
    row = schedules.split('data-read-control="PULLS"', 1)[1].split("</tr>", 1)[0]
    for part in ('data-reading-label="Reading…" disabled>Reading…', 'aria-valuenow="61"', "120 of 194",
                 "3 min 0 s elapsed", "about 3 min left", PULL_STEPS[1]):
        assert part in row
    assert "Pull requests · 120 of 194" in schedules
    assert 'http-equiv="refresh"' not in schedules

    detail = client.get(f"/runs/{run_id}").text
    assert f'data-activity-detail="{run_id}"' in detail
    assert 'data-step-order="1" data-state="DONE"' in detail
    assert 'data-step-order="2" data-state="RUNNING"' in detail
    assert 'data-step-order="3" data-state="PENDING"' in detail
    assert "about 3 min left" in detail and 'http-equiv="refresh"' not in detail
    activity = client.get(f"/activity.json?run_id={run_id}").json()
    assert activity["detail"]["steps"][1]["count"] == "120 of 194"

    work = client.get("/work/pulls").text
    assert "Check now" not in work
    assert 'data-freshness-reading href="/settings/schedules">Reading…' in work

    progress.step("Publishing")
    run.end_run(conn, run_id, "OK")
    finished = client.get(f"/runs/{run_id}").text
    assert "data-activity-detail" not in finished
    assert 'data-step-order="3" data-state="DONE"' in finished
