"""Pages, actions and the guard (Design §6, §9; Part 2 §7; Part 3 §11-6)."""

import re
from datetime import timedelta

import pytest

from pmd.config import Config
from pmd.data import hand, run as records
from pmd.run.controller import feed
from pmd.web import guard
from pmd.web.app import safe_back, with_query

from .conftest import NOW, ORIGIN, post


def add_project(client, key="ALPHA", name="Alpha launch"):
    return post(client, "/projects", {"key": key, "name": name, "scope_note": "Ship the beta."})


# ------------------------------------------------------------------ guard

PAGES = ("/", "/today", "/work/pulls", "/work/issues", "/work/reviews", "/graph", "/timeline", "/units", "/people", "/settings/project", "/settings/agent",
         "/settings/schedules", "/settings/general", "/projects/new", "/changes")


@pytest.mark.parametrize("path", PAGES)
def test_pages_carry_security_headers_and_use_system_fonts(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == guard.CSP
    assert response.headers["x-frame-options"] == "DENY"
    assert "set-cookie" not in response.headers
    assert "fonts.googleapis.com" not in response.text
    assert not re.search(r'\.(?:woff2?|ttf|otf)\b', response.text)
    assert all(re.match(r'<script\b[^>]*\bsrc=', tag) for tag in re.findall(r'<script\b[^>]*>', response.text))


def test_post_without_own_header_is_refused(client):
    r = client.post("/projects", data={"key": "ALPHA", "name": "x"}, headers={"Origin": ORIGIN})
    assert r.status_code == 403


def test_post_from_another_origin_is_refused(client):
    r = client.post("/projects", data={"key": "ALPHA", "name": "x"},
                    headers={"Origin": "https://evil.example", "X-PMD-Request": "1"})
    assert r.status_code == 403
    r = client.post("/projects", data={"key": "ALPHA", "name": "x"}, headers={"X-PMD-Request": "1"})
    assert r.status_code == 403  # no Origin at all


def test_unknown_host_is_refused(client):
    assert client.get("/", headers={"Host": "pmd.evil.example"}).status_code == 400


def test_tailscale_identity():
    cfg = Config(allowed_login="owner@example.com", tailnet_name="laptop.tail1234.ts.net")
    h = {"host": "laptop.tail1234.ts.net"}
    assert guard.check(cfg, "GET", h)[0] == 403
    assert guard.check(cfg, "GET", {"host": "127.0.0.1:8787", "x-forwarded-for": "100.64.0.1"})[0] == 403
    assert guard.check(cfg, "GET", {**h, "tailscale-user-login": "Owner@Example.com"}) is None
    assert guard.check(cfg, "GET", {**h, "tailscale-user-login": "someone@else.com"})[0] == 403
    assert guard.check(cfg, "GET", {"host": "127.0.0.1:8787"}) is None
    assert guard.check(cfg, "GET", {"host": "[::1]:8787"})[0] == 400  # ::1 not in allowed names
    post_ok = {**h, "origin": "https://laptop.tail1234.ts.net", "x-pmd-request": "1", "tailscale-user-login": "owner@example.com"}
    assert guard.check(cfg, "POST", post_ok) is None


def test_redirect_targets_stay_on_site():
    assert safe_back("//evil.example/x", "/") == "/"
    assert safe_back("https://evil.example", "/") == "/"
    assert safe_back("/\\evil", "/") == "/"
    assert safe_back("/p/A?tab=gates#g-1", "/") == "/p/A?tab=gates#g-1"
    assert with_query("/p/A?tab=gates&msg=old#g-1", msg="New") == "/p/A?tab=gates&msg=New#g-1"


# ------------------------------------------------------------------ pages and actions

def test_empty_today(client):
    r = client.get("/today")
    assert "<b>0</b><span>Projects</span>" in r.text and "Add your first project" in r.text
    assert "<b>0</b><span>Gates need your call</span>" in r.text


def test_project_flow_shows_days_left_on_today(client, conn):
    r = add_project(client)
    assert r.status_code == 200 and "Project added" in r.text
    assert str(r.url).startswith(f"{ORIGIN}/p/ALPHA?tab=gates")

    r = post(client, "/p/ALPHA/gates", {"key": "G1", "name": "Beta to pilot users", "date": "2026-11-27"})
    assert "Gate added" in r.text
    gid = hand.list_gates(conn, hand.get_project(conn, "ALPHA")["id"])[0]["id"]

    today = client.get("/today").text
    assert "<b>1</b><span>Projects</span>" in today
    assert "3 working days left" in today and "Beta to pilot users" in today
    assert "You have not set a value yet." in today

    post(client, f"/p/ALPHA/gates/{gid}/items", {"text": "Pilot users can sign in"})
    post(client, f"/p/ALPHA/gates/{gid}/items", {"text": "Support runbook written"})
    iid = hand.list_items(conn, [gid])[gid][0]["id"]
    r = post(client, f"/p/ALPHA/items/{iid}/state", {"state": "MET", "evidence_url": "https://example.com/x"})
    assert "Marked met." in r.text
    assert "1 of 2 met" in client.get("/today").text

    r = post(client, f"/p/ALPHA/gates/{gid}/health", {"value": "AT_RISK", "note": "pilot list late", "back": "/today"})
    assert r.url.path == "/today"
    today = client.get("/today").text
    assert 'class="chip warn"' in today and "At risk" in today and "pilot list late" in today


def test_status_is_never_colour_alone(client, conn):
    add_project(client)
    post(client, "/p/ALPHA/gates", {"key": "G1", "name": "Beta", "date": "2026-11-27"})
    html = client.get("/today").text + client.get("/p/ALPHA?tab=gates").text
    chips = re.findall(r'<span class="chip [^"]*">(.*?)</span>', html, re.S)
    assert chips
    for sticker in chips:
        icon, word = re.match(r'<i aria-hidden="true">(.*?)</i>(.*)', sticker.strip(), re.S).groups()
        assert icon.strip() and word.strip(), sticker


def test_past_gate_shows_days_past(client):
    add_project(client)
    post(client, "/p/ALPHA/gates", {"key": "G0", "name": "Kickoff", "date": "2026-11-20"})
    today = client.get("/today").text
    assert "2 working days past" in today and "record the outcome" in today


def test_input_error_comes_back_as_message(client):
    add_project(client)
    r = add_project(client)
    assert r.status_code == 200 and "exists already" in r.text
    r = post(client, "/p/ALPHA/gates", {"key": "G1", "name": "Beta", "date": "soon"})
    assert "must be a date" in r.text


def test_tasks_tab_shows_late_tasks(client):
    add_project(client)
    post(client, "/p/ALPHA/gates", {"key": "G1", "name": "Beta", "date": "2026-12-04"})
    r = post(client, "/p/ALPHA/tasks", {"key": "1.023", "title": "Sign-in library", "owner": "Rani",
                                         "gate_key": "G1", "finish": "2026-11-23", "status": "IN_PROGRESS"})
    assert "Task added." in r.text and "1d late" in r.text and "1 late" in r.text


def test_archive_hides_project_and_settings_restores_it(client):
    add_project(client)
    post(client, "/p/ALPHA/state", {"state": "ARCHIVED"})
    assert "Alpha launch" not in client.get("/today").text
    settings = client.get("/settings/general").text
    assert "Alpha launch" in settings
    post(client, "/p/ALPHA/state", {"state": "ACTIVE", "back": "/settings/general"})
    assert "Alpha launch" in client.get("/today").text


def test_delete_project_needs_key(client):
    add_project(client)
    r = post(client, "/p/ALPHA/delete", {"confirm_key": "nope"})
    assert "Type the project key ALPHA" in r.text
    r = post(client, "/p/ALPHA/delete", {"confirm_key": "ALPHA"})
    assert "Project ALPHA deleted." in r.text
    assert client.get("/p/ALPHA").status_code == 404


def test_cannot_touch_another_projects_gate(client, conn):
    add_project(client, "AA", "First")
    add_project(client, "BB", "Second")
    post(client, "/p/AA/gates", {"key": "G1", "name": "Beta", "date": "2026-12-04"})
    gid = hand.list_gates(conn, hand.get_project(conn, "AA")["id"])[0]["id"]
    r = post(client, f"/p/BB/gates/{gid}/health", {"value": "LATE"})
    assert "no longer exists" in r.text
    assert hand.latest_confirmations(conn, [gid]) == {}


def test_time_zone_setting(client):
    r = post(client, "/settings/time-zone", {"time_zone": "Mars/Olympus"})
    assert "is not a time zone name" in r.text
    r = post(client, "/settings/time-zone", {"time_zone": "Asia/Jakarta"})
    assert "Time zone saved." in r.text and "Tuesday 24 November 2026" in r.text


def test_no_font_is_loaded_by_stylesheet(client):
    css = client.get("/static/pmd.css").text
    assert "system-ui" in css and "@font-face" not in css and "fonts.googleapis.com" not in css


def test_sidebar_marks_current_page(client):
    for path in ("/", "/today", "/work/pulls", "/work/issues", "/work/reviews", "/timeline", "/graph", "/units",
                 "/people", "/settings/project"):
        sidebar = client.get(path).text.split('id="page-sidebar"', 1)[1].split('</aside>', 1)[0]
        assert re.findall(r'<a href="([^"]*)" aria-current="page">', sidebar) == [path]
        my_work, pm_work = sidebar.split('<div class="sec">PM work</div>')
        assert '<div class="sec">My work</div>' in my_work
        assert re.findall(r'<a href="([^"]*)"', pm_work) == [
            "/today", "/timeline", "/graph", "/units", "/people", "/settings/project",
        ]
        assert 'href="/changes"' not in sidebar and 'href="/runs"' not in sidebar


def test_pm_navigation_and_refresh_button(client, conn):
    for path, crumb in (("/today", "Today"), ("/timeline", "Timeline"), ("/graph", "Graph"), ("/units", "Units"),
                        ("/people", "People"), ("/changes", "Today / Changes")):
        page = client.get(path).text
        assert f'<span class="crumb">PM work / {crumb}</span>' in page
        assert 'data-reading-label="Refreshing…">↻ Refresh</button>' in page
        subnav = page.split('aria-label="PM work">', 1)[1].split("</nav>", 1)[0]
        assert re.findall(r'<a href="([^"]*)"', subnav) == ["/today", "/timeline", "/graph", "/units", "/people"]
        tabs = page.split('id="phone-tabs"', 1)[1].split("</nav>", 1)[0]
        assert re.findall(r'</span>([^<]+)</a>', tabs) == ["My work", "Agent", "Today", "Timeline", "PM work"]
    for path in ("/", "/work/pulls", "/work/issues", "/work/reviews", "/work/agent", "/settings/schedules"):
        assert "data-pm-refresh" not in client.get(path).text
    run_id = records.start_run(conn, "HAND", "", False, NOW, feed="TICK")
    page = client.get("/today").text
    assert f'data-pm-refresh data-refresh-run="{run_id}"' in page
    assert 'data-reading-label="Refreshing…" disabled>Refreshing…</button>' in page


def test_refresh_post_preserves_project_and_view_and_refuses_a_running_read(client, conn, monkeypatch):
    hand.create_project(conn, "BETA", "Beta rollout")
    spawned = []
    monkeypatch.setattr(client.app.state, "spawn", spawned.append)
    timeline = "/timeline?view=table&p=BETA"
    assert 'action="/refresh?p=BETA"' in client.get(timeline).text
    assert client.post("/refresh?p=BETA").status_code == 403
    started = post(client, "/refresh?p=BETA", {"back": timeline})
    assert started.url.path == "/timeline" and dict(started.url.params) == {"view": "table", "p": "BETA", "msg": "Run started."}
    assert post(client, "/refresh").url.path == "/today"
    assert "Choose an active project and try again." in post(client, "/refresh?p=MISSING").text
    records.start_run(conn, "HAND", "BETA", False, NOW, feed="DOCS")
    assert "A run or onboarding is in progress" in post(client, "/refresh?p=BETA", {"back": timeline}).text
    assert spawned == [["refresh", "--project", "BETA"], ["refresh"]]


def test_project_scope_filters_today(client, conn):
    run_id = records.start_run(conn, "HAND", "", True, NOW)
    snap = records.insert(conn, "snapshot", {"run_id": run_id, "created_at": records.stamp(NOW)})
    for number, (key, name) in enumerate((("ALPHA", "Alpha launch"), ("BETA", "Beta rollout")), 1):
        project = hand.create_project(conn, key, name)
        repo = f"https://github.com/pmd-test-fixtures/mock-{key.lower()}"
        source = hand.add_source(conn, project, repo)
        records.insert(conn, "pr_state", {"snapshot_id": snap, "project_id": project, "source_id": source,
                       "number": number, "state": "OPEN", "title": f"Mock PR {key}", "src_url": f"{repo}/pull/{number}"})
        records.insert(conn, "change", {"snapshot_id": snap, "project_id": project, "grp": "hand",
                       "subject_type": "project", "subject_key": f"Mock change {key}", "kind": "name", "change": "CHANGED"})
    records.end_run(conn, run_id, "OK")
    records.publish(conn, snap)

    first, second = ('<h2><a href="/p/ALPHA">Alpha launch</a></h2>', '<h2><a href="/p/BETA">Beta rollout</a></h2>')
    all_projects = client.get("/today").text
    unknown = client.get("/today?p=UNKNOWN").text
    scoped = client.get("/today?p=ALPHA").text
    assert first in all_projects and second in all_projects
    assert first in unknown and second in unknown
    assert first in scoped and second not in scoped
    assert 'data-project-scope="ALPHA"' in scoped
    assert 'data-project-scope=""' in unknown
    today = client.get("/today?p=BETA").text
    assert "Since yesterday" in today and "Mock change BETA" not in today and "Mock change ALPHA" not in today
    changes = client.get("/changes?p=BETA").text
    assert "Mock change BETA" in changes and "Mock change ALPHA" not in changes


def test_project_scope_selects_timeline_units_and_people(client, conn):
    run_id = records.start_run(conn, "HAND", "", True, NOW)
    snap = records.insert(conn, "snapshot", {"run_id": run_id, "created_at": records.stamp(NOW)})
    for key in ("ALPHA", "BETA"):
        project = hand.create_project(conn, key, f"Project {key}")
        hand.set_project_team(conn, project, f"Person {key}")
        source = hand.add_source(conn, project, f"https://github.com/pmd-test-fixtures/mock-{key.lower()}")
        conn.execute("UPDATE project_setting SET wbs_source_id = ?, wbs_path = 'WBS.csv' WHERE project_id = ?", (source, project))
        records.insert(conn, "task_state", {"snapshot_id": snap, "project_id": project, "key": "T1", "title": f"Task {key}",
                       "start": "2026-11-20", "finish": "2026-11-28", "status": "IN_PROGRESS", "src_source_id": source, "src_path": "WBS.csv"})
        records.insert(conn, "fact", {"snapshot_id": snap, "project_id": project, "subject_type": "UNIT",
                       "subject_key": f"Unit {key}", "kind": "unit.exists", "src_path": "aidlc-state.md"})
    records.end_run(conn, run_id, "OK")
    records.publish(conn, snap)

    for path, label in (("/timeline", "Task"), ("/units", "Unit"), ("/people", "Person")):
        scoped = client.get(path + "?p=BETA").text
        assert f"{label} BETA" in scoped and f"{label} ALPHA" not in scoped
    timeline = client.get("/timeline?p=BETA").text.split('<svg class="timeline"', 1)[1].split("</svg>", 1)[0]
    assert 'class="today-line"' in timeline and 'class="bar-progress"' in timeline and "fill=" not in timeline


def test_today_summarizes_the_digest_and_links_to_the_story_and_history(client, config, conn):
    hand.create_project(conn, "ALPHA", "Alpha launch")
    for day in (NOW - timedelta(days=1), NOW):
        assert feed(config, "digest", now=day, trigger="hand").result == "OK"
    today = client.get("/today").text.split('id="since-yesterday"', 1)[1]
    assert "PMD digest · 2026-11-24" not in today and 'href="/story/2026-11-24"' in today
    assert 'href="/changes/2026-11-24"' in today and "Open digest" in today
    assert 'href="/changes/2026-11-23"' in client.get("/changes").text
    earlier = client.get("/changes/2026-11-23")
    assert earlier.status_code == 200 and "PMD digest · 2026-11-23" in earlier.text
    story = client.get("/story/2026-11-24")
    assert story.status_code == 200 and 'class="card slide story-card' in story.text
    assert "data-pm-refresh" in story.text and "data-pm-refresh" in earlier.text
    assert earlier.headers["content-security-policy"] == story.headers["content-security-policy"] == guard.CSP


def test_settings_tabs_and_legacy_routes(client):
    add_project(client)
    add_project(client, "BETA", "Beta rollout")
    settings = client.get("/settings?p=BETA", follow_redirects=False)
    assert settings.status_code == 303 and settings.headers["location"] == "/settings/project?p=BETA"
    for tab, content in (("project", "Edit project"), ("agent", "Agent mode per source"),
                         ("schedules", "Rebuild baseline"), ("general", "Holidays for all projects")):
        page = client.get(f"/settings/{tab}?p=BETA").text
        assert f'href="/settings/{tab}?p=BETA" aria-current="page"' in page
        assert content in page
    assert "All projects is selected; showing Alpha launch" in client.get("/settings/project").text
    legacy = client.get("/p/BETA?tab=sources").text
    assert 'href="/settings/project" aria-current="page"' in legacy
    assert "Beta rollout" in legacy and "Look for new setup" in legacy
    runs = client.get("/runs?p=BETA", follow_redirects=False)
    assert runs.status_code == 303 and runs.headers["location"] == "/settings/schedules?p=BETA"


def test_schedule_form_validates_and_saves_atomically(client, conn):
    form = {"work_hours": "08:30-19:15", "feed.pulls.every_minutes": "5", "feed.issues.every_minutes": "1440",
            "feed.docs.every_minutes": "60", "feed.prose.every_minutes": "120", "feed.health.at": "00:00",
            "feed.digest.at": "23:59", "feed.pulls.enabled": "1"}
    page = client.get("/settings/schedules").text
    assert "Read on a schedule" in page and 'class="card schedules-card schedules-off"' in page
    assert re.search(r'name="feed.docs.every_minutes"[^>]* disabled>', page)
    assert "Turn on scheduled reads to edit feed schedules." in post(client, "/settings/schedules", form).text
    on = post(client, "/settings/schedules", {"schedule_toggle": "1", "schedule_enabled": "1"})
    assert "Scheduled reads are on." in on.text and hand.get_setting(conn, "schedule_enabled") == "1"
    assert not re.search(r'name="feed.docs.every_minutes"[^>]* disabled>', on.text)
    for key, value, error in (("feed.pulls.every_minutes", "4", "5 to 1440 minutes"),
                              ("feed.issues.every_minutes", "1441", "5 to 1440 minutes"),
                              ("feed.health.at", "24:00", "00:00 to 23:59"),
                              ("work_hours", "09:00–18:00", "HH:MM-HH:MM"),
                              ("work_hours", "20:00-08:00", "must be before the end")):
        result = post(client, "/settings/schedules", {**form, key: value})
        assert error in result.text
        assert hand.get_setting(conn, "work_hours") is None
        assert hand.get_setting(conn, "feed.pulls.every_minutes") is None
    result = post(client, "/settings/schedules", form)
    assert "Schedules saved." in result.text and 'value="08:30-19:15"' in result.text
    assert all(hand.get_setting(conn, key) == value for key, value in form.items())
    assert hand.get_setting(conn, "feed.issues.enabled") == "0"
    off = post(client, "/settings/schedules", {"schedule_toggle": "1"})
    assert "Scheduled reads are off." in off.text and hand.get_setting(conn, "schedule_enabled") == "0"
    assert hand.get_setting(conn, "feed.pulls.every_minutes") == "5"


def test_schedules_starts_scoped_reads_and_baseline(client, conn, monkeypatch):
    hand.create_project(conn, "ALPHA", "Alpha launch")
    hand.create_project(conn, "BETA", "Beta rollout")
    baseline = records.start_run(conn, "HAND", "BETA", True, NOW - timedelta(minutes=4))
    conn.execute("UPDATE run SET result = 'OK', ended_at = ?, model_cost = 2.10 WHERE id = ?", (records.stamp(NOW), baseline))
    spawned = []
    monkeypatch.setattr(client.app.state, "spawn", spawned.append)
    page = client.get("/settings/schedules?p=BETA").text
    assert "Last baseline" in page and "4 min 0 s" in page and "The last baseline cost $2.10" in page
    assert 'action="/feeds/docs/run"' in page and 'action="/settings/schedules/baseline"' in page
    read = post(client, "/feeds/docs/run?p=BETA")
    rebuild = post(client, "/settings/schedules/baseline?p=BETA", {"project": "BETA"})
    assert spawned == [["feed", "docs", "--trigger", "hand", "--project", "BETA"], ["baseline", "--project", "BETA"]]
    for result in (read, rebuild):
        assert result.url.path == "/settings/schedules" and result.url.params["p"] == "BETA"
        assert "Run started" in result.text
    detail = client.get(f"/runs/{baseline}")
    assert detail.status_code == 200 and detail.headers["content-security-policy"] == guard.CSP
    assert "Baseline · hand" in detail.text


def test_freshness_uses_success_and_enabled_failures(client, conn):
    hand.set_setting(conn, "schedule_enabled", "1")

    def finish(feed, result, minutes):
        start = NOW + timedelta(minutes=minutes - 1)
        run_id = records.start_run(conn, "SCHEDULE", "", False, start, feed=feed)
        conn.execute("UPDATE run SET result = ?, ended_at = ? WHERE id = ?",
                     (result, records.stamp(start + timedelta(minutes=1)), run_id))

    finish("DOCS", "OK", -15)
    finish("PULLS", "OK", -30)
    finish("HEALTH", "FAILED", -24 * 60 - 1)
    assert "Up to date · 08:45" in client.get("/").text
    finish("DOCS", "FAILED", -10)
    assert "1 feed failed" in client.get("/").text
    finish("PULLS", "FAILED", -9)
    assert "2 feeds failed" in client.get("/").text
    hand.set_setting(conn, "feed.pulls.enabled", "0")
    assert "1 feed failed" in client.get("/").text
    finish("DOCS", "OK", -5)
    assert "Up to date · 08:55" in client.get("/").text


def test_not_found_page(client):
    r = client.get("/p/NOPE")
    assert r.status_code == 404 and "Nothing here." in r.text
