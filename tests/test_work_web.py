"""My work pages with invented projects and stored read results."""

import json
import re
from collections import Counter
from datetime import timedelta
from xml.etree import ElementTree

import pytest

from pmd.data import hand, run as records, work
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
    owner = hand.add_person(conn, "Mock Owner")
    hand.set_setting(conn, "owner_person_id", str(owner))
    hand.add_alias(conn, owner, "GITHUB", "mock-owner")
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
    save_item(conn, web, "PR", 13, "Widget layout review", "WAITING_REVIEW", "REVIEWER")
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

    conn.execute("INSERT INTO work_event (work_item_id, github_id, kind, at, body, actor_raw, url) VALUES "
                 "(?, 'mock-event-1', 'COMMENT', ?, 'Earlier comment', 'mock-reviewer', ?)",
                 (pr, (NOW - timedelta(minutes=30)).isoformat(), SOURCE))
    conn.execute("INSERT INTO agent_action (work_item_id, kind, started_at, ended_at, result, pushed_sha, summary) VALUES "
                 "(?, 'APPLY_INPUT', ?, ?, 'PUSHED', 'fake-revision', 'Updated the fixture')",
                 (pr, (NOW - timedelta(minutes=8)).isoformat(), WHEN))
    conn.execute("INSERT INTO escalation (work_item_id, kind, question, context, options, recommended, prepared, created_at) "
                 "VALUES (?, 'QUESTION', 'Which behaviour?', ?, ?, 1, 'Prepared <change>', ?)",
                 (pr, json.dumps({"comment": "Reviewer context"}), json.dumps(["Keep the old behaviour", "Use the new behaviour"]), WHEN))
    seen = (NOW + timedelta(minutes=1)).isoformat()
    links = [{"from_source_id": api, "from_kind": "PR", "from_number": 11, "kind": kind,
              "to_source_id": end, "to_kind": end_kind, "to_number": number, "src_url": SOURCE}
             for kind, end, end_kind, number in (("CLOSES", web, "ISSUE", 21), ("REFERENCES", api, "PR", 99))]
    work.replace_links(conn, {(api, "PR", 11)}, links, seen)
    return api


def test_work_overview_matches_needs_you_and_sidebar(client, conn, saved_work):
    response = client.get("/?p=WIDGET")
    assert response.status_code == 200
    text = response.text
    count = work.needs_you(conn, "WIDGET")["count"]
    assert count == 4 and f"{count} things need you." in text and "Your work." in text
    assert "Which behaviour?" in text and "Gate needs your call" in text and "Pilot review" in text
    assert f'href="{GITHUB}{API}/pull/12"' in text and "Review widget caching" in text
    assert "Pull requests read today 08:55 · Issues read today 08:50" in text and f"OFF on {API}, {WEB}" in text
    sidebar = text.split('<aside class="side"', 1)[1].split("</aside>", 1)[0]
    assert sidebar.index('href="/today?p=WIDGET"') < sidebar.index('href="/work/pulls?p=WIDGET"')
    assert sidebar.index('href="/timeline?p=WIDGET"') < sidebar.index('href="/graph?p=WIDGET"')
    assert all(label in sidebar for label in ("4 open pull requests", "1 open issue", "1 review owed"))
    assert '<span class="own ag">agent</span>' in text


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


def test_work_details_and_read_only_escalation(client, saved_work):
    response = client.get(PR + "?p=WIDGET")
    assert response.status_code == 200
    text = response.text
    for word in ("feature/refresh → main", "Changes requested", "Passing", "Clean", "2 files", "+19", "−3",
                 "Agent mode", "Open escalation", "Which behaviour?", "Reviewer context", "Prepared &lt;change&gt;",
                 "Keep the old behaviour", "Use the new behaviour · Recommended", "CLOSES", "REFERENCES", SOURCE):
        assert word in text
    assert text.index("Updated the fixture") < text.index("Earlier comment")
    assert '<span class="own ag">agent</span>' in text and '<span class="own">hand</span>' in text
    assert "<form" not in text and "<button" not in text.split("<main", 1)[1]

    response = client.get(ISSUE + "?p=WIDGET")
    assert response.status_code == 200
    for word in ("mock-opener", "mock-owner", "fixture-bug", "Path to close", "CLOSES", SOURCE):
        assert word in response.text
    assert f'href="{PR}?p=WIDGET">widget-api#11</a>' in response.text
    assert client.get(PR + "?p=LAB").status_code == 200  # source keys are local to a project
    assert client.get(ISSUE + "?p=LAB").status_code == 404
    for path in ("/work/pulls/api/500", "/work/issues/web/nope", "/work/issues/unknown/21", "/p/UNKNOWN/graph"):
        response = client.get(path)
        assert response.status_code == 404 and "Back to Today" in response.text
    assert "Open on GitHub" not in client.get("/work/issues/api/21?p=LAB").text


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
    assert f'href="{GITHUB}{API}/pull/31" class="lrow work-row"' in text
    assert 'href="/work/pulls/web/13?p=WIDGET" class="lrow work-row"' in text
    assert "Your pull requests waiting on others" in text and "Ready widget export" not in text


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


def test_legacy_pulls_and_check_now(client, saved_work, monkeypatch):
    response = client.get("/pulls?p=WIDGET&f=agent", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/work/pulls?p=WIDGET&f=agent"
    commands = []
    monkeypatch.setattr(client.app.state, "spawn", commands.append)
    assert client.post("/work/check?p=WIDGET").status_code == 403
    response = post(client, "/work/check?p=WIDGET")
    assert commands == [["tick", "--trigger", "hand"]]
    assert response.url.path == "/" and response.url.params["p"] == "WIDGET"


def test_no_owner_and_no_login_reasons(client, conn):
    text = client.get("/").text
    assert "Choose the owner" in text and 'href="/settings/general">Settings → General' in text
    owner = hand.add_person(conn, "Owner without alias")
    hand.set_setting(conn, "owner_person_id", str(owner))
    for path in ("/", "/work/pulls", "/work/issues", "/work/reviews", "/graph"):
        assert "Add a GitHub alias" in client.get(path).text
