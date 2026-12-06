"""My work pages with invented projects and stored read results."""

import json
import re
import sys
from collections import Counter
from datetime import timedelta
from html import unescape
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from pmd.data import hand, retention, run as records, work
from pmd.model import cli, codex_editor, stream
from pmd.run import controller
from pmd.web.present import relative_time
from pmd.work import loop
from .conftest import NOW, post

API = "pmd-test-fixtures/widget-api"
WEB = "pmd-test-fixtures/widget-web"
LAB = "pmd-test-fixtures/sandbox-lab"
GITHUB = "https://github.com/"
WHEN = NOW.isoformat()
PR = "/work/pulls/api/11"
ISSUE = "/work/issues/web/21"
SOURCE = GITHUB + API + "/pull/11#issuecomment-1"


def save_item(conn, source, kind, number, title, state, turn="OWNER", **fields):
    details = {"active": True, "owner_logins": ["mock-owner"], **fields.pop("details", {})}
    github_state = state if state in ("MERGED", "CLOSED") else "OPEN"
    return work.upsert_item(conn, {
        "source_id": source, "kind": kind, "number": number, "title": title, "state": state, "turn": turn,
        "github_state": github_state, "author_raw": "mock-owner" if kind == "PR" else "mock-opener",
        "changed_at": WHEN, "checked_at": WHEN, "details": json.dumps(details), "turn_person_id": None,
        "base": "", "head": "", "head_sha": "", "url": "", "draft": 0, "merge_state": "UNKNOWN",
        "review_state": "NONE", "checks_state": "NONE", **fields,
    })


@pytest.fixture
def saved_work(conn):
    hand.set_setting(conn, "work_login", "mock-owner")
    pid = hand.create_project(conn, "WIDGET", "Widget project")
    other = hand.create_project(conn, "LAB", "Lab project")
    api = hand.add_source(conn, pid, GITHUB + API, key="api")
    web = hand.add_source(conn, pid, GITHUB + WEB, key="web")
    lab = hand.add_source(conn, other, GITHUB + LAB, key="api")
    gate = hand.create_gate(conn, pid, "G1", "Pilot review", "2026-11-27")
    run_id = records.start_run(conn, "HAND", "", True, NOW)
    snap = records.insert(conn, "snapshot", {"run_id": run_id, "created_at": WHEN})
    records.insert(conn, "proposal", {"snapshot_id": snap, "gate_id": gate, "value": "AT_RISK", "floor": "ON_TRACK",
                                      "floor_rule": "DAYS", "produced_by": "RULES", "reasons": "[]"})
    evidence = hand.create_item(conn, gate, "Widget builds")
    hand.add_link(conn, evidence, "PR", f"{API}#11")
    pr_url = GITHUB + API + "/pull/11"
    records.insert(conn, "pr_state", {"snapshot_id": snap, "project_id": pid, "source_id": api,
                                      "number": 11, "state": "OPEN", "title": "Widget refresh",
                                      "src_source_id": api, "src_url": pr_url})
    records.insert(conn, "pr_state", {"snapshot_id": snap, "project_id": pid, "source_id": api, "number": 99,
                                      "state": "OPEN", "title": "Teammate follow-up",
                                      "src_url": GITHUB + API + "/pull/99"})
    records.end_run(conn, run_id, "OK")
    records.publish(conn, snap)
    for feed, minute in (("PULLS", 5), ("ISSUES", 10)):
        stamp = (NOW - timedelta(minutes=minute)).isoformat()
        records.insert(conn, "source_checkpoint", {"snapshot_id": snap, "source_id": api, "part": feed,
                                                  "run_id": run_id, "read_at": stamp})

    pr = save_item(conn, api, "PR", 11, "Widget <refresh & format>", "NEEDS_YOU", url=pr_url,
                   head="feature/refresh", base="main", head_sha="fake-revision", merge_state="CLEAN",
                   checks_state="PASSING", review_state="CHANGES_REQUESTED",
                   details={"additions": 19, "deletions": 3, "changed_files": 2,
                            "reviewers": [{"reviewer_raw": "mock-reviewer", "state": "CHANGES_REQUESTED"}]})
    save_item(conn, api, "PR", 12, "Ready widget export", "READY_TO_MERGE", url=GITHUB + API + "/pull/12")
    save_item(conn, web, "PR", 13, "Widget layout review", "WAITING_REVIEW", "REVIEWER",
              details={"turn_reviewer": "mock-reviewer"}, turn_person_id=hand.add_person(conn, "Reviewer display name"))
    save_item(conn, web, "PR", 14, "Earlier widget merge", "MERGED", "NOBODY")
    save_item(conn, web, "PR", 15, "Widget agent refresh", "AGENT_WORKING", "AGENT")
    save_item(conn, web, "ISSUE", 21, "Widget slow load", "PR_OPEN", details={
        "assignees": ["mock-owner"], "labels": ["fixture-bug"],
        "closing_pr": {"number": 11, "repository": API, "source_key": "api", "title": "Widget refresh", "url": pr_url},
    }, url=GITHUB + WEB + "/issues/21")
    save_item(conn, api, "ISSUE", 22, "Earlier widget issue", "CLOSED", "NOBODY")
    save_item(conn, api, "REVIEW_OWED", 31, "Review widget caching", "OPEN", url=GITHUB + API + "/pull/31")
    save_item(conn, lab, "PR", 11, "Lab fixture pull", "WAITING_REVIEW", "REVIEWER")
    save_item(conn, lab, "ISSUE", 21, "Lab fixture issue", "NEW", url="http://example.test/issue")
    save_item(conn, lab, "REVIEW_OWED", 31, "Review lab dataset", "OPEN", url=GITHUB + LAB + "/pull/31")

    event_id = conn.execute("INSERT INTO work_event (work_item_id, github_id, kind, at, body, actor_raw, url) VALUES "
                            "(?, 'mock-event-1', 'COMMENT', ?, ?, 'mock-reviewer', ?)",
                            (pr, (NOW - timedelta(minutes=30)).isoformat(), "Earlier comment\nReviewer context", SOURCE)).lastrowid
    conn.execute("INSERT INTO agent_action (work_item_id, kind, started_at, ended_at, result, pushed_sha, summary) VALUES "
                 "(?, 'APPLY_INPUT', ?, ?, 'PUSHED', 'fake-revision', 'Updated the fixture')",
                 (pr, (NOW - timedelta(minutes=8)).isoformat(), WHEN))
    conn.execute("INSERT INTO escalation (work_item_id, kind, question, context, options, recommended, prepared, created_at) "
                 "VALUES (?, 'QUESTION', 'Which behaviour?', ?, ?, 1, 'Prepared <change>', ?)",
                 (pr, json.dumps({"event_ids": [event_id]}), json.dumps(["Keep the old behaviour", "Use the new behaviour"]), WHEN))
    seen = (NOW + timedelta(minutes=1)).isoformat()
    links = [{"from_source_id": api, "from_kind": "PR", "from_number": 11, "kind": kind,
              "to_source_id": end, "to_kind": end_kind, "to_number": number, "src_url": SOURCE}
             for kind, end, end_kind, number in (("CLOSES", web, "ISSUE", 21), ("REFERENCES", api, "PR", 99))]
    work.replace_links(conn, {(api, "PR", 11)}, links, seen)
    return api


def test_pr_timeline_links_posted_doubts(client, conn, saved_work):
    action_id = conn.execute("SELECT id FROM agent_action WHERE kind = 'APPLY_INPUT'").fetchone()[0]
    question = GITHUB + API + "/pull/11#issuecomment-2"
    reply = GITHUB + API + "/pull/11#discussion_r3"
    conn.execute("UPDATE agent_action SET reply_urls = ? WHERE id = ?", (json.dumps([question, reply]), action_id))
    conn.execute("INSERT INTO work_reply (action_id, body, sent_url) VALUES (?, ?, ?)",
                 (action_id, "PMD agent: I wasn't sure about the label. Reply here if it should be different.", question))

    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    assert f'<a class="src" href="{question}">Asked on the PR</a>' in response.text
    assert f'<a class="src" href="{reply}">Reply</a>' in response.text
    assert f'<a class="src" href="{question}">Reply</a>' not in response.text


def test_work_overview_matches_needs_you_and_sidebar(client, conn, saved_work):
    response = client.get("/?p=WIDGET")
    assert response.status_code == 200
    text = response.text
    count = work.needs_you(conn, "WIDGET")["count"]
    assert count == 4 and f"{count} things need you." in text and "Your work." in text
    assert "Which behaviour?" in text and "Gate needs your call" in text and "Pilot review" in text
    assert f'href="{GITHUB}{API}/pull/12"' in text and "Review widget caching" in text
    assert "Agent service not running" in text and f"OFF on {API}, {WEB}" in text
    sidebar = text.split('id="page-sidebar"', 1)[1].split("</aside>", 1)[0]
    assert sidebar.index('href="/work/pulls?p=WIDGET"') < sidebar.index('href="/today?p=WIDGET"')
    assert sidebar.index('href="/timeline?p=WIDGET"') < sidebar.index('href="/graph?p=WIDGET"')
    assert all(label in sidebar for label in ("4 open pull requests", "1 open issue", "1 review owed"))
    assert '<span class="chip work"><i aria-hidden="true">⟳</i>agent</span>' in text


@pytest.mark.parametrize(("path", "query", "shown", "hidden"), [
    ("/work/pulls", {"f": "needs"}, "Ready widget export", "Widget layout review"),
    ("/work/pulls", {"f": "agent"}, "Widget agent refresh", "Ready widget export"),
    ("/work/pulls", {"f": "waiting"}, "Widget layout review", "Ready widget export"),
    ("/work/pulls", {"f": "merged"}, "Earlier widget merge", "Widget layout review"),
    ("/work/pulls", {"repo": WEB}, "Widget layout review", "Ready widget export"),
    ("/work/issues", {"f": "withpr"}, "Widget slow load", "Earlier widget issue"),
    ("/work/issues", {"f": "closed"}, "Earlier widget issue", "Widget slow load"),
    ("/work/issues", {"repo": API}, "No issues match these filters.", "Widget slow load"),
])
def test_work_list_filters(client, saved_work, path, query, shown, hidden):
    response = client.get(path, params={"p": "WIDGET", **query})
    assert response.status_code == 200
    assert shown in response.text and hidden not in response.text


def test_work_details_and_escalation_controls(client, saved_work):
    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    text = response.text
    for word in ("feature/refresh → main", "Changes requested", "Passing", "Clean", "2 files", "+19", "−3",
                 "Agent mode", "Closes", "References", SOURCE):
        assert word in text
    card = text.split('class="card esc s12"', 1)[1].split("</section>", 1)[0]
    assert '<div class="section-title">⚑ A reviewer asked</div>' in card
    assert '<h2 class="esc-q">Which behaviour?</h2>' in card
    assert '<span class="esc-label">Drafted reply</span>' in card
    assert '<textarea name="draft" rows="4" maxlength="16000">Prepared &lt;change&gt;</textarea>' in card
    assert 'value="Keep the old behaviour"><span>Keep the old behaviour</span></button>' in card
    assert 'value="Use the new behaviour"><span>Use the new behaviour</span><small>Recommended</small></button>' in card
    assert '<span class="soft">Earlier comment Reviewer context</span>' in card
    timeline = text.split('<h2 class="section-title">Timeline</h2>', 1)[1]
    assert timeline.index("Updated the fixture") < timeline.index("Earlier comment")
    assert '<span class="chip work"><i aria-hidden="true">⟳</i>agent</span>' in text and '<span class="chip neutral"><i aria-hidden="true">◌</i>hand</span>' in text
    assert "Dismiss" in text and "Pause" in text

    response = client.get(ISSUE + "?p=WIDGET")
    assert response.status_code == 200
    for word in ("mock-opener", "mock-owner", "fixture-bug", "Path to close", "Closes", SOURCE):
        assert word in response.text
    assert f'href="{PR}?p=WIDGET">widget-api#11</a>' in response.text
    assert client.get(PR + "?p=LAB").status_code == 200  # source keys are local to a project
    assert client.get(ISSUE + "?p=LAB").status_code == 404
    for path in ("/work/pulls/api/500", "/work/issues/web/nope", "/work/issues/unknown/21", "/p/UNKNOWN/graph"):
        response = client.get(path)
        assert response.status_code == 404 and "Back to Today" in response.text
    assert "Open on GitHub" not in client.get("/work/issues/api/21?p=LAB").text


def test_unsure_escalation_shows_choices_instruction_and_details(client, conn, saved_work):
    item_id = conn.execute("SELECT work_item_id FROM work_event").fetchone()[0]
    options = ["Apply the limit.", "Allow the exception.", "Do it this way: …", "I'll do it myself"]
    context = {"head_sha": "8079ff2ad36e", "event_ids": [], "input_urls": [],
               "cases": [{"question": "A second question?"}]}
    escalation_id = conn.execute(
        "INSERT INTO escalation (work_item_id, kind, rule, question, context, options, recommended, created_at) "
        "VALUES (?, 'UNSURE', 'R-W6 case 1', 'Which limit should I use?', ?, ?, 0, ?)",
        (item_id, json.dumps(context), json.dumps(options), WHEN),
    ).lastrowid

    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    page = response.text
    assert all(not {"primary", "plain"} <= set(classes.split())
               for classes in re.findall(r'<[^>]+\sclass="([^"]+)"', page))
    card = page.split(f'id="escalation-{escalation_id}"', 1)[1].split("</section>", 1)[0]
    details = card.split('<details class="esc-more">', 1)[1].split("</details>", 1)[0]
    assert page.count("R-W6 case 1") == 1 and "<code>R-W6 case 1</code>" in details
    assert "<code>8079ff2</code>" in details
    assert '<p class="esc-reason">It stopped instead of guessing.</p>' in card
    assert "<li>A second question?</li>" in card
    textareas = re.findall(r'<textarea\b[^>]*\bname="text"[^>]*>', page)
    assert len(textareas) == 1 and " required " in textareas[0]
    assert "Or tell the agent what to do" in card
    assert 'value="TEXT"' not in page
    values = re.findall(r'<button\b[^>]*\bname="choice"\s+value="([^"]+)"', card)
    assert Counter(map(unescape, values)) == Counter(options)
    assert "head_sha" not in page


@pytest.mark.parametrize(("kind", "limit", "label", "tries"), [
    ("UNSURE", "2", "Attempt limit", "two tries"),
    ("UNSURE", "1", "Attempt limit", "one try"),
    ("CHECKS", "2", "Checks still fail", "two tries"),
])
def test_attempt_limit_escalation_card(client, conn, saved_work, kind, limit, label, tries):
    hand.set_setting(conn, "agent_attempts_per_day", limit)
    item_id = conn.execute("SELECT work_item_id FROM work_event").fetchone()[0]
    escalation_id = conn.execute("""
        INSERT INTO escalation (work_item_id, kind, rule, question, recommended, created_at)
        VALUES (?, ?, 'R-W8', 'Today''s attempt limit was reached.', 0, ?) RETURNING id
    """, (item_id, kind, WHEN)).fetchone()[0]

    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    card = unescape(response.text.split(f'id="escalation-{escalation_id}"', 1)[1].split("</section>", 1)[0])
    assert f'<div class="section-title">⚑ {label}</div>' in card
    assert f"The agent stops after {tries} a day on the same task. If you answer, it tries again at its next run." in card
    assert "Today's attempt limit is reached." not in card


def test_legacy_input_escalation_shows_the_input(client, conn, saved_work):
    item_id, event_id = conn.execute("SELECT work_item_id, id FROM work_event").fetchone()
    escalation_id = conn.execute(
        "INSERT INTO escalation (work_item_id, kind, rule, question, context, options, recommended, created_at) "
        "VALUES (?, 'RULE', 'R-W6 case 4', 'Should I apply this input?', ?, ?, 0, ?)",
        (item_id, json.dumps({"event_ids": [event_id]}), json.dumps(["Ignore this input"]), WHEN),
    ).lastrowid

    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    card = response.text.split(f'id="escalation-{escalation_id}"', 1)[1].split("</section>", 1)[0]
    body, details = card.split('<details class="esc-more">', 1)
    assert "This repository now accepts input from anyone who can comment." in body
    assert "project team" not in body
    assert "Details · 1 input" in details
    assert "<b>mock-reviewer</b> · Comment" in details
    assert f'<a class="src" href="{SOURCE}">Open on GitHub</a>' in details


def test_agent_settings_validate_and_save(client, conn, saved_work):
    endpoint = f"/settings/agent/sources/{saved_work}"
    fields = {"mode": "ASK", "check_command": "test -f example.txt", "protected_paths": "docs/\n**/schema.yml",
              "branch_prefix": "pmd/fixture/", "max_lines": "120", "max_files": "6", "check_network": "1"}
    assert "Missing" in client.get("/settings/agent").text
    for mode in ("ASK", "AUTO"):
        assert "Confirm the agent" in post(client, endpoint, dict(fields, mode=mode)).text
    assert not conn.execute("SELECT 1 FROM source_agent").fetchone()
    assert "Git branch prefix" in post(client, endpoint, dict(fields, confirm="1", branch_prefix="bad../")).text
    assert "Changed lines must be between" in post(client, endpoint, dict(fields, confirm="1", max_lines="-1")).text
    assert "Agent source settings saved." in post(client, endpoint, dict(fields, confirm="1")).text
    row = dict(conn.execute("SELECT * FROM source_agent").fetchone())
    assert row["mode"] == "ASK" and row["check_command"] == fields["check_command"]
    assert row["input_from"] == "TEAM"
    assert json.loads(row["protected_paths"]) == ["docs/", "**/schema.yml"]
    assert (row["branch_prefix"], row["max_lines"], row["max_files"], row["check_network"]) == ("pmd/fixture/", 120, 6, 1)
    page = client.get("/settings/agent").text
    assert "selected>ASK" in page and "Act on input from" not in page
    assert "My work follows GitHub user mock-owner (the read token's user)." in page
    source_form = page.split(f'action="{endpoint}"', 1)[1].split("</form>", 1)[0]
    for label in ("Merging", "Merge approved PRs", "Merge method", "Don't merge into",
                  "Wait after the approval (minutes)", "Delete the branch after merging", "Ask reviewers again after a fix",
                  "The GitHub write token needs Contents and Pull requests write access to merge and to ask for reviews."):
        assert label in source_form
    for field, value, warning in (
        ("merge_approved", "2", "Merge approved PRs is not a valid choice."),
        ("merge_method", "FAST_FORWARD", "Merge method is not a valid choice."),
        ("merge_exclude_bases", "/release/*", "Enter branch patterns"),
        ("merge_wait_minutes", "-1", "Wait after approval must be between 0 and 1440."),
        ("merge_wait_minutes", "1441", "Wait after approval must be between 0 and 1440."),
        ("delete_branch", "2", "Delete the branch after merging is not a valid choice."),
        ("rerequest_review", "2", "Ask reviewers again after a fix is not a valid choice."),
    ):
        assert warning in post(client, endpoint, dict(fields, confirm="1", **{field: value})).text
    merging = {"merge_approved": "1", "merge_method": "REBASE", "merge_exclude_bases": "release/*\n deploy",
               "merge_wait_minutes": "0", "delete_branch": "1", "rerequest_review": "0"}
    assert "Agent source settings saved." in post(client, endpoint, dict(fields, confirm="1", **merging)).text
    row = conn.execute("""
        SELECT merge_approved, merge_method, merge_exclude_bases, merge_wait_minutes, delete_branch, rerequest_review
        FROM source_agent
    """).fetchone()
    assert tuple(row) == (1, "REBASE", '["release/*", "deploy"]', 0, 1, 0)
    limits = {"agent_daily_budget_usd": "8.50", "agent_action_budget_usd": "1.75", "agent_actions_per_tick": "4",
              "agent_attempts_per_day": "1", "agent_poll_seconds": "15", "agent_refresh_minutes": "30"}
    assert "positive dollar amount" in post(client, "/settings/agent/limits", dict(limits, agent_action_budget_usd="NaN")).text
    assert hand.get_setting(conn, "agent_daily_budget_usd") == "10.00"
    page = client.get("/settings/agent").text
    assert "Check GitHub every (seconds)" in page and "Re-read every PR at least every (minutes)" in page
    for field, invalid, warning in (("agent_poll_seconds", ("4", "3601"), "between 5 and 3600"),
                                    ("agent_refresh_minutes", ("0", "1441"), "between 1 and 1440")):
        assert hand.get_setting(conn, field) == "10"
        for value in invalid:
            assert warning in post(client, "/settings/agent/limits", dict(limits, **{field: value})).text
            assert hand.get_setting(conn, field) == "10"
    assert "Agent limits saved." in post(client, "/settings/agent/limits", limits).text
    assert {key: hand.get_setting(conn, key) for key in limits} == limits


def test_pr_detail_shows_the_next_github_action(client, conn, saved_work):
    url = "/work/pulls/api/12"
    assert "Merging is off for this repository" in client.get(url).text
    hand.save_source_agent(conn, saved_work, {"mode": "AUTO", "confirm": "1", "merge_approved": "1"})
    conn.execute("UPDATE work_item SET head_sha = 'fixture-head', base = 'dev' WHERE source_id = ? AND number = 12",
                 (saved_work,))
    assert "Waiting for an approval on the latest commit" in client.get(url).text
    details = {"active": True, "approved_head": True, "approved_at": WHEN, "mergeable": True, "raw_merge_status": "blocked"}
    for raw_status, line in (("blocked", "Waiting for GitHub: required checks or branch rules"),
                             ("clean", "Merges at 09:10 (10 minutes after the approval)"),
                             ("behind", "Will update the branch with `dev`")):
        details["raw_merge_status"] = raw_status
        conn.execute("UPDATE work_item SET details = ? WHERE source_id = ? AND number = 12", (json.dumps(details), saved_work))
        assert line in client.get(url).text


def test_pause_item_dismiss_and_answer_once(client, conn, saved_work):
    calls = []
    client.app.state.spawn = calls.append
    assert "Resume agent" in post(client, "/work/agent/pause", {"paused": "1"}).text
    assert hand.get_setting(conn, "agent_paused") == "1"
    assert "Pause agent" in post(client, "/work/agent/pause", {"paused": "0"}).text
    item_id, event_id = conn.execute("SELECT work_item_id, id FROM work_event").fetchone()
    endpoint = f"/work/items/{item_id}/control"
    for control in ("PAUSED", "RESUMED", "OWNER_TAKES", "HANDED_BACK", "DISMISS_INPUT"):
        response = post(client, endpoint, {"control": control, "event_id": str(event_id)})
        assert "Item control saved." in response.text
    assert "This input is no longer available" in post(client, endpoint, {"control": "DISMISS_INPUT", "event_id": event_id}).text
    assert [tuple(row) for row in conn.execute("SELECT control, note FROM work_control ORDER BY id")] == [
        ("PAUSED", ""), ("RESUMED", ""), ("OWNER_TAKES", ""), ("HANDED_BACK", ""), ("DISMISS_INPUT", str(event_id))]
    escalation_id = conn.execute("SELECT id FROM escalation").fetchone()[0]
    endpoint = f"/work/escalations/{escalation_id}/answer"
    fields = {"choice": "TEXT", "text": "Use the existing format."}
    assert "Answer saved." in post(client, endpoint, fields).text
    assert "already has an answer" in post(client, endpoint, fields).text
    assert [tuple(row) for row in conn.execute("SELECT choice, text FROM escalation_answer")] == [
        ("TEXT", "Use the existing format.")]
    assert calls == [["tick", "--trigger", "hand"]]


def test_pr_chat_stores_messages_and_validates_form(client, conn, saved_work):
    page = f"{PR}?p=WIDGET"
    endpoint = f"{PR}/chat?p=WIDGET"
    assert "Chat with the agent" not in client.get(page).text
    assert post(client, endpoint, {"body": "Off"}).status_code == 404
    conn.execute("INSERT INTO source_agent(source_id, mode) VALUES (?, 'ASK')", (saved_work,))
    assert client.post(endpoint, data={"body": "Unverified request"}).status_code == 403

    for body, error in ((" \n ", "Enter a message"), ("a" * 20001, "20,000 characters or fewer")):
        assert error in post(client, endpoint, {"body": body}).text
    assert conn.execute("SELECT count(*) FROM work_chat").fetchone()[0] == 0

    message = "**What changed?** <script>example()</script> [unsafe](javascript:example)"
    response = post(client, endpoint, {"body": message})
    assert "Chat with the agent" in response.text and "<strong>What changed?</strong>" in response.text
    assert "&lt;script&gt;example()" in response.text and 'href="javascript:' not in response.text
    assert [tuple(row) for row in conn.execute("SELECT role, body FROM work_chat")] == [("OWNER", message)]
    conn.execute("UPDATE work_item SET github_state = 'CLOSED' WHERE source_id = ? AND number = 11", (saved_work,))
    closed = client.get(page).text
    assert "<strong>What changed?</strong>" in closed and 'id="work-chat-body"' not in closed
    assert post(client, endpoint, {"body": "This cannot be sent."}).status_code == 404


def test_pr_chat_status_shows_work_step_and_pushed_reply(client, conn, saved_work):
    endpoint = f"{PR}/chat.json?p=WIDGET"
    conn.execute("INSERT INTO source_agent(source_id, mode) VALUES (?, 'AUTO')", (saved_work,))
    item = conn.execute("SELECT id FROM work_item WHERE source_id = ? AND number = 11", (saved_work,)).fetchone()[0]
    message = work.add_chat_message(conn, item, "OWNER", "Make the example clearer.", at=NOW)
    action = conn.execute("""
        INSERT INTO agent_action(work_item_id, kind, started_at, step)
        VALUES (?, 'CHAT', ?, 'Running checks') RETURNING id
    """, (item, WHEN)).fetchone()[0]
    conn.execute("UPDATE work_chat SET action_id = ? WHERE id = ?", (action, message))
    running = client.get(endpoint).json()
    assert running["pending"] and running["step"] == "Running checks"
    assert "The agent is working: Running checks" in running["html"]

    sha = "3" * 40
    with conn:
        conn.execute("UPDATE agent_action SET result = 'PUSHED', ended_at = ?, pushed_sha = ? WHERE id = ?", (WHEN, sha, action))
        work.add_chat_message(conn, item, "AGENT", "The **example** is clearer.", action_id=action, at=NOW)
    response = client.get(endpoint)
    finished = response.json()
    assert response.headers["Cache-Control"] == "no-store"
    assert not finished["pending"] and finished["step"] == ""
    assert finished["html"].index("Make the example clearer.") < finished["html"].index("The <strong>example</strong> is clearer.")
    assert f"{GITHUB}{API}/commit/{sha}" in finished["html"]


def test_action_artifacts_are_plain_text_and_missing_ids_404(config, client, conn, saved_work):
    action_id = conn.execute("SELECT id FROM agent_action").fetchone()[0]
    escalation_id = conn.execute("SELECT id FROM escalation").fetchone()[0]
    folder = config.data_dir / "actions" / str(action_id)
    folder.mkdir(parents=True)
    payload = "<script>example()</script>\n"
    for name, route in (("diff.patch", "diff"), ("check.log", "check-log")):
        (folder / name).write_text(payload, encoding="utf-8")
        response = client.get(f"/work/actions/{action_id}/{route}")
        assert response.status_code == 200 and response.headers["content-type"].startswith("text/plain")
        assert response.headers["x-content-type-options"] == "nosniff" and response.text == payload
        assert client.get(f"/work/actions/2000/{route}").status_code == 404
    conn.execute("UPDATE escalation SET action_id = ?, prepared = ? WHERE id = ?",
                 (action_id, str(folder / "diff.patch"), escalation_id))
    page = client.get(PR + "?p=WIDGET").text
    assert f'/work/actions/{action_id}/diff">Show prepared diff' in page
    assert f'/work/actions/{action_id}/check-log">Show check log' in page
    assert payload.strip() not in page


def test_digest_starts_with_my_work_and_uses_same_lines_in_story(config, client, conn, saved_work):
    conn.execute("UPDATE agent_action SET model_cost = 0.75")
    outcome = controller.feed(config, "digest", trigger="hand", now=NOW + timedelta(minutes=5), project_key="WIDGET")
    assert outcome.result == "OK"
    digest = conn.execute("SELECT * FROM digest").fetchone()
    text = digest["text"]
    cards = json.loads(digest["cards"])
    assert text.split("\n\n")[1].startswith("My work\n")
    assert "Needs you: 4" in text and "PRs: 4 open" in text and "Issues: 1 open" in text
    kinds = [card["kind"] for card in cards]
    waiting = kinds.index("WAITING")
    assert kinds[waiting + 1] == "AGENT"
    assert any("Which behaviour?" in line for line in cards[waiting]["lines"])
    assert "1 apply input" in text and "1 escalations raised" in text and "$0.75" in text
    assert all(card["title"] in text and all(line in text for line in card["lines"]) for card in cards)
    assert "1 apply input" in client.get(f"/story/{digest['day']}").text


@pytest.mark.parametrize(("path", "widget", "lab"), [
    ("/", "Widget slow load", "Lab fixture issue"),
    ("/work/pulls", "Ready widget export", "Lab fixture pull"),
    ("/work/issues", "Widget slow load", "Lab fixture issue"),
    ("/work/reviews", "Review widget caching", "Review lab dataset"),
    ("/graph", "Widget slow load", "Lab fixture issue"),
])
def test_work_pages_follow_project_scope(client, saved_work, path, widget, lab):
    response = client.get(path)
    assert response.status_code == 200
    assert widget in response.text and lab in response.text
    response = client.get(path, params={"p": "WIDGET"})
    assert response.status_code == 200
    assert widget in response.text and lab not in response.text


def test_reviews_links_to_github_and_to_owned_pr(client, saved_work):
    text = client.get("/work/reviews?p=WIDGET").text
    assert f'href="{GITHUB}{API}/pull/31" class="row lrow work-row"' in text
    assert 'href="/work/pulls/web/13?p=WIDGET" class="row lrow work-row"' in text
    assert "Your pull requests waiting on others" in text and "Ready widget export" not in text
    overview = client.get("/?p=WIDGET").text
    waiting = overview.split("Widget layout review", 1)[1].split("</div>", 1)[0]
    assert "mock-reviewer" in waiting and "Reviewer display name" not in waiting


def test_graph_svg_and_table_share_links(client, saved_work):
    response = client.get("/p/WIDGET/graph")
    assert response.status_code == 200 and 'data-project-scope="WIDGET"' in response.text
    svg = re.search(r'<svg [^>]*class="work-graph".*?</svg>', response.text, re.S)[0]
    assert "Widget &lt;refresh &amp; format&gt;" in svg and "Lab fixture issue" not in svg
    root = ElementTree.fromstring(svg)
    assert {PR + "?p=WIDGET", GITHUB + API + "/pull/99", SOURCE} <= {a.attrib["href"] for a in root.findall("{*}a")}
    owner_node = next(a.find("{*}g") for a in root.findall("{*}a") if a.attrib["href"] == PR + "?p=WIDGET")
    assert {"graph-node-owner", "graph-project-violet"} <= set(owner_node.attrib["class"].split())
    svg_kinds = Counter(re.findall(r'text-anchor="middle">([A-Z_]+)</text>', svg))
    assert svg_kinds == {"CLOSES": 1, "REFERENCES": 1}
    text = client.get("/graph?p=WIDGET&view=table").text
    assert 'class="work-graph"' not in text and "Read by" in text and SOURCE in text
    assert Counter(re.findall(r"<td>([A-Z_]+)</td>", text)) == svg_kinds
    assert "Earlier widget merge" not in response.text
    assert "Earlier widget merge" in client.get("/graph?p=WIDGET&open=0").text
    assert "Teammate follow-up" in client.get("/graph?p=WIDGET&scope=all").text
    assert "EVIDENCE_FOR" in client.get("/graph?p=WIDGET&gates=1").text


def test_graph_limit_asks_for_a_filter(client, conn, saved_work):
    for number in range(200, 351):
        save_item(conn, saved_work, "PR", number, f"Bulk fixture {number}", "IDLE", "NOBODY")
    text = client.get("/graph?p=WIDGET").text
    assert "Apply a filter to show 150 nodes or fewer." in text and 'class="work-graph"' not in text
    assert 'class="work-graph"' in client.get("/graph?p=LAB").text


def test_local_model_link_opens_the_source_fact(client, conn, saved_work):
    project = hand.get_project(conn, "WIDGET")["id"]
    docs = hand.add_source(conn, project, "https://example.test/widget-docs.git")
    snapshot = conn.execute("SELECT snapshot_id FROM current_snapshot").fetchone()[0]
    source = {"src_path": "plan/widget.md", "src_source_id": docs, "src_commit": "mock-revision", "src_line_from": 2,
              "read_by": "MODEL", "quote": "Widget refresh depends on the teammate follow-up."}
    fact = records.insert(conn, "fact", {"snapshot_id": snapshot, "project_id": project, "kind": "link.stated",
                                       "subject_type": "PR", "subject_key": f"{saved_work}#11", **source})
    conn.execute("UPDATE work_link SET read_by = :read_by, quote = :quote, src_path = :src_path, "
                 "src_source_id = :src_source_id, src_commit = :src_commit, src_line_from = :src_line_from, src_url = NULL "
                 "WHERE kind = 'REFERENCES'", source)
    href = f"/facts/{fact}?snapshot={snapshot}"
    for path in ("/graph?p=WIDGET", "/graph?p=WIDGET&view=table", PR + "?p=WIDGET"):
        assert f'href="{href}"' in client.get(path).text
    assert source["quote"] in client.get(href).text


def test_legacy_pulls_redirect_and_check_now_is_removed(client, saved_work):
    response = client.get("/pulls?p=WIDGET&f=agent", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/work/pulls?p=WIDGET&f=agent"
    assert "Check now" not in client.get("/?p=WIDGET").text
    assert post(client, "/work/check?p=WIDGET").status_code == 404


def test_empty_work_login_reason(client, conn):
    hand.create_project(conn, "OWNER", "Owner fixture")
    owner = hand.add_person(conn, "Digest person")
    hand.set_setting(conn, "owner_person_id", str(owner))
    for path in ("/", "/work/pulls", "/work/issues", "/work/reviews", "/graph", "/settings/agent"):
        assert "My work needs the GitHub read token; the agent service reads your GitHub login from it." in client.get(path).text


def test_codex_stream_is_visible_before_the_action_finishes(config, conn, saved_work, tmp_path, monkeypatch):
    reply = dict(outcome="NO_CHANGE", summary="Checked the example", inputs=[], conflicts=[], doubts=[])
    items = [
        {"type": "reasoning", "text": "r" * 8001},
        {"type": "command_execution", "command": "cat example.py", "exit_code": 0,
         "aggregated_output": "Discard this prefix" + "o" * 2000},
        {"type": "file_change", "changes": [{"path": "example.py", "kind": "update"}]},
        {"type": "agent_message", "text": "Finished reading."},
    ]
    jsonl = "\n".join(["not json", '{"type":"unknown"}', *(
        json.dumps({"type": "item.completed", "item": item}) for item in items
    )])
    real_run = stream.run

    def run(args, **kwargs):
        output = args[args.index("--output-last-message") + 1]
        script = f"""
import sqlite3, sys, time
from pathlib import Path
print({codex_editor.STARTED!r}, file=sys.stderr, flush=True)
assert ".pmd-input/action.json" in sys.stdin.read()
print({jsonl!r}, flush=True)
with sqlite3.connect({str(config.db_path)!r}) as conn:
    while not conn.execute("SELECT 1 FROM agent_activity WHERE kind = 'MESSAGE'").fetchone():
        time.sleep(0.03)
Path({output!r}).write_text({json.dumps(reply)!r})
"""
        return real_run([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(codex_editor.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(stream, "run", run)
    item = work.work_item_detail(conn, "api", "PR", 11, project_key="WIDGET")["item"]
    tree = SimpleNamespace(path=tmp_path, seconds_left=lambda: 5, changed_paths=set,
                           head=lambda: item["head_sha"], merge_parent=lambda: None)
    tick = loop.WorkTick(conn, config, None, NOW, None, tree_factory=lambda *a, **kw: tree)
    action_id = tick.action(item, "CHAT")
    tick.start_artifacts(action_id)
    attempt = loop.Attempt(tick, action_id, item, [], "CHAT")
    report, cost = attempt.model({}, 1, 0)
    attempt.validate(report, None)
    assert cost == 0 and tick._action_row(action_id)["result"] == "NO_CHANGE"
    rows = conn.execute("SELECT kind, text FROM agent_activity WHERE action_id = ? ORDER BY id", (action_id,)).fetchall()
    assert [row["kind"] for row in rows] == [
        "STEP", "STEP", "ATTEMPT", "REASONING", "COMMAND", "FILE", "MESSAGE", "STEP", "STEP",
    ]
    assert rows[2]["text"] == "Attempt 1 of 2 · codex · gpt-6.2-sol · high"
    assert rows[3]["text"] == "r" * 7999 + "…"
    assert rows[4]["text"] == "cat example.py\nExit code 0\n…" + "o" * 2000
    assert rows[5]["text"] == "example.py" and rows[-1]["text"] == "No change"


def test_attempt_records_returned_provider_switch(config, conn, saved_work, tmp_path):
    reply = dict(outcome="NO_CHANGE", summary="Checked the example", inputs=[], conflicts=[], doubts=[])
    tree = SimpleNamespace(path=tmp_path, seconds_left=lambda: 5)
    tick = loop.WorkTick(conn, config, None, NOW, None, tree_factory=lambda *a, **kw: tree,
                         model=lambda *a, **kw: cli.CliResult(reply, provider="claude"))
    item = work.work_item_detail(conn, "api", "PR", 11, project_key="WIDGET")["item"]
    action_id = tick.action(item, "CHAT")
    tick.start_artifacts(action_id)
    assert loop.Attempt(tick, action_id, item, [], "CHAT").model({}, 1, 1) is not None
    attempts = [row[0] for row in conn.execute("""
        SELECT text FROM agent_activity WHERE action_id = ? AND kind = 'ATTEMPT' ORDER BY id
    """, (action_id,))]
    assert attempts == ["Attempt 1 of 2 · codex · gpt-6.2-sol · high", "Attempt 1 of 2 · claude · Provider switch"]


def test_activity_cursor_and_agent_page_show_separate_actions(client, conn, saved_work):
    hand.set_setting(conn, "time_zone", "Asia/Jakarta")
    conn.execute("INSERT INTO source_agent(source_id, mode) VALUES (?, 'ASK')", (saved_work,))
    pr = work.work_item_detail(conn, "api", "PR", 11, project_key="WIDGET")["item"]["id"]
    issue = work.work_item_detail(conn, "web", "ISSUE", 21, project_key="WIDGET")["item"]["id"]
    running_at = work.stamp(NOW - timedelta(minutes=3))
    running = []
    for item, kind, label in ((pr, "CHAT", "Reading the PR"), (issue, "WORK_ISSUE", "Reading the issue")):
        action_id = conn.execute("""
            INSERT INTO agent_action(work_item_id, kind, started_at, step) VALUES (?, ?, ?, ?) RETURNING id
        """, (item, kind, running_at, label)).fetchone()[0]
        running.append(action_id)
    for index in range(4):
        conn.execute("INSERT INTO agent_activity(action_id, at, kind, text) VALUES (?, ?, 'MESSAGE', ?)",
                     (running[0], running_at, f"Example activity {index}"))
    action = conn.execute("SELECT id FROM agent_action WHERE result = 'PUSHED'").fetchone()[0]
    finished_at = work.stamp(NOW - timedelta(minutes=4))
    conn.execute("UPDATE agent_action SET ended_at = ?, started_at = ? WHERE id = ?",
                 (finished_at, work.stamp(NOW - timedelta(minutes=6, seconds=10)), action))
    after = conn.execute("SELECT min(id) FROM agent_activity WHERE action_id = ?", (running[0],)).fetchone()[0]
    endpoint = f"/work/actions/{running[0]}/activity.json"
    feed = client.get(endpoint, params={"after": after}).json()
    assert feed["running"] and feed["result"] is None and feed["step"] == "Reading the PR"
    assert [row["text"] for row in feed["rows"]] == [f"Example activity {i}" for i in range(4)]
    assert feed["rows"][0]["title"] == "2026-11-24 15:57:00 WIB"
    assert client.get("/work/actions/9999/activity.json").status_code == 404

    agent = client.get("/work/agent?p=WIDGET").text
    assert all(f'id="working-action-{action_id}"' in agent for action_id in running)
    assert "Reading the PR" in agent and "Reading the issue" in agent
    assert "running for " in agent and ">3 min 0 s</time>" in agent
    assert "Example activity 1" in agent and "Example activity 0" not in agent
    assert "Recently finished" in agent and ">4 min ago</time>" in agent and "took 2 min 10 s" in agent
    for url, action_id in zip((PR, ISSUE), running):
        detail = client.get(url + "?p=WIDGET").text
        assert f'data-agent-live-panel="{action_id}"' in detail

    conn.executemany("UPDATE agent_action SET result = 'NO_CHANGE', ended_at = ? WHERE id = ?",
                     [(finished_at, action_id) for action_id in running])
    feed = client.get(endpoint, params={"after": feed["rows"][-1]["id"]}).json()
    assert not feed["running"] and feed["result"] == "NO_CHANGE"
    assert [row["text"] for row in feed["rows"]] == ["No change"]
    idle = client.get("/work/agent?p=WIDGET").text
    assert "Idle · last finished" in idle and "last action " in idle
    detail = client.get(PR + "?p=WIDGET").text
    assert "Show what the agent did" in detail and "Example activity 3" not in detail
    fresh = client.get("/activity.json", params={"item_id": pr, "action_version": "old"}).json()
    assert fresh["agent_actions"] == [] and "Show what the agent did" in fresh["work_history_html"]


@pytest.mark.parametrize(("seconds", "expected"), [
    (0, "just now"), (59, "just now"), (60, "1 min ago"), (240, "4 min ago"), (3599, "59 min ago"),
    (3600, "1 h ago"), (10800, "3 h ago"), (86399, "23 h ago"), (86400, "1 d ago"), (172800, "2 d ago"),
])
def test_relative_time_boundaries(seconds, expected):
    assert relative_time(work.stamp(NOW - timedelta(seconds=seconds)), NOW) == expected


def test_retention_prunes_activity_with_finished_action_artifacts(config, conn, saved_work):
    item = work.work_item_detail(conn, "api", "PR", 11, project_key="WIDGET")["item"]
    actions = {}
    for result in ("NO_CHANGE", "PREPARED"):
        at = work.stamp(NOW - timedelta(days=20))
        action_id = conn.execute("""
            INSERT INTO agent_action(work_item_id, kind, started_at, step) VALUES (?, 'CHAT', ?, 'Checking') RETURNING id
        """, (item["id"], at)).fetchone()[0]
        conn.execute("UPDATE agent_action SET ended_at = ?, result = ? WHERE id = ?", (at, result, action_id))
        folder = config.data_dir / "actions" / str(action_id)
        folder.mkdir(parents=True)
        (folder / "action.log").touch()
        actions[result] = action_id, folder

    retention.prune_action_artifacts(conn, config.data_dir / "actions", NOW, 14)
    for result, (action_id, folder) in actions.items():
        kept = result == "PREPARED"
        assert folder.exists() == kept
        assert bool(conn.execute("SELECT 1 FROM agent_activity WHERE action_id = ?", (action_id,)).fetchone()) == kept
        assert conn.execute("SELECT result FROM agent_action WHERE id = ?", (action_id,)).fetchone()[0] == result
