"""Phase 5, offline, with invented GitHub answers."""

import json
import sqlite3
from datetime import timedelta
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from pmd.adapters import links, object_ref
from pmd.data import hand, run as records, work
from pmd.graph.layout import layout, render_svg
from pmd.run import controller, digest
from pmd.work import queue
from pmd.work.actions import issue
from pmd.work.loop import WorkTick
from pmd.work.state import State, controls, issue_state, pr_state
from pmd.work.writer import WriteRefused, write_item

from .fixtures import saved_work
from .test_feeds import setup_linked
from .test_run import WED, rows

REPO = "example-fixtures/demo"
ROOT = f"/repos/{REPO}"


def test_owner_detection(conn):
    hand.create_project(conn, "OWNER", "Owner fixture")
    assert work.my_prs(conn)["reason"] == "Choose who My work tracks in Settings → Project → Overview."
    person = hand.add_person(conn, "Robin")
    hand.set_setting(conn, "owner_person_id", str(person))
    hand.add_alias(conn, person, "DOC", "Robin")
    assert work.owner_logins(conn)[0] == set()
    assert work.my_issues(conn)["reason"] == "Add a GitHub username for Robin in Settings → Project → Team."
    hand.add_alias(conn, person, "GITHUB", "Mixed-Case")
    assert work.owner_logins(conn) == ({"mixed-case"}, "")


@pytest.fixture
def source(config, conn, monkeypatch):
    mock, factory, pid, gate = setup_linked(conn, monkeypatch)
    owner = hand.add_person(conn, "Owner")
    hand.add_alias(conn, owner, "GITHUB", "RANI-P")
    hand.set_setting(conn, "owner_person_id", str(owner))
    hand.set_project_team(conn, pid, "Reviewer")
    reviewer = hand.project_team(conn, pid)[0]
    reviewer_id = conn.execute("SELECT id FROM person WHERE display_name = ?", (reviewer,)).fetchone()[0]
    hand.add_alias(conn, reviewer_id, "GITHUB", "bayu-dev")
    conn.execute("UPDATE project_setting SET prose_reading = 0, branch_unit_pattern = ?, task_key_pattern = ? WHERE project_id = ?",
                 ("unit/<unit>; <unit>/<topic>", r"\b\d\.\d{3}\b", pid))
    answers = saved_work(REPO, mock["pulls"])
    mock["github_answers"] = {ROOT + path: answer for path, answer in answers.items()}

    def run(name="BASELINE", minute=0):
        kwargs = {"now": WED + timedelta(minutes=minute), "github_factory": factory}
        out = controller.run(config, **kwargs) if name == "BASELINE" else controller.feed(config, name, trigger="hand", **kwargs)
        assert out.result == "OK", out
        return out

    return mock, run, pid, gate


def test_baseline_and_feeds_publish_work_and_links(conn, source):
    mock, run, _, _ = source
    baseline = run()
    mine = work.my_prs(conn, "DEMO")["items"]
    assert [(w["number"], w["state"], w["turn"]) for w in mine] == [(12, "CONFLICT", "OWNER")]
    assert [w["number"] for w in work.reviews_owed(conn)["items"]] == [13]
    issues = work.my_issues(conn)["items"]
    assert [(w["number"], w["state"], w["turn"]) for w in issues] == [(1, "PR_OPEN", "OWNER")]
    assert work.my_prs(conn, "OTHER")["items"] == []
    detail = work.work_item_detail(conn, "demo", "PR", 12)
    events = {e["kind"]: e for e in detail["events"]}
    assert (events["COMMENT"]["trusted"], events["REVIEW_COMMENT"]["trusted"]) == (1, 0)
    assert events["REVIEW_COMMENT"]["line"] == 7 and detail["item"]["base"] == "beta/stubs"
    assert detail["details"]["reviewers"][0]["reviewer_raw"] == "bayu-dev"
    assert work.work_item_detail(conn, "demo", "ISSUE", 1)["details"]["closing_pr"]["number"] == 12
    snapshot = rows(conn, "link", baseline.snapshot_id)
    assert {r["kind"] for r in snapshot} == {"CLOSES", "REFERENCES", "DEPENDS_ON", "STACKED_ON", "PARENT_OF", "SAME_TASK", "SAME_UNIT"}
    assert all(r["src_path"] or r["src_url"] for r in snapshot)
    assert {(r["from_number"], r["to_number"]) for r in snapshot if r["kind"] == "CLOSES"} == {(12, 1)}
    outside = next(r for r in snapshot if r["to_source_id"] is None)
    assert (outside["to_kind"], outside["to_number"], outside["to_url"]) == (
        None, None, "https://github.com/synthetic-neighbour/untracked/issues/8")
    assert {(r["kind"], r["subject_key"]) for r in rows(conn, "blocker", baseline.snapshot_id)} >= {
        ("LINK_OPEN", "12"), ("CONFLICT", "12")}
    graph = work.graph_data(conn, "DEMO", "mine", True, True)
    assert {n["kind"] for n in graph["nodes"]} == {"PR", "ISSUE", "OUTSIDE", "GATE"}
    assert "EVIDENCE_FOR" in {edge["kind"] for edge in graph["links"]}
    assert conn.execute("SELECT count(*) FROM work_link WHERE gone_at IS NULL").fetchone()[0] == len(snapshot)
    starting_events = conn.execute("SELECT count(*) FROM work_event").fetchone()[0]
    pulls = run("pulls", 15)
    issues = run("issues", 30)
    run("pulls", 45)
    run("issues", 60)
    assert conn.execute("SELECT count(*) FROM work_event").fetchone()[0] == starting_events
    requests = mock["requests"]
    assert any(path.endswith("/pulls/12/comments") and params["since"] == mine[0]["checked_at"]
               for path, params, _ in requests if "since" in params)
    assert any(path.endswith("/issues/1/sub_issues") and etag == '"sub-issues"' for path, _, etag in requests)
    for outcome in (baseline, pulls, issues):
        logged = conn.execute("SELECT method, status FROM work_request WHERE tick_id = ?", (outcome.run_id,)).fetchall()
        assert logged and all(m == "GET" for m, _ in logged)
        assert len(logged) == conn.execute("SELECT count(*) FROM request_log WHERE run_id = ?", (outcome.run_id,)).fetchone()[0]


def test_project_owners_apply_to_feeds_pages_and_agents(conn, client, source, monkeypatch):
    mock, run, first, _ = source
    global_person = work.owner_person_id(conn)
    second = hand.create_project(conn, "SECOND", "Second fixture")
    hand.set_project_team(conn, second, "Reviewer")
    teammate = hand.project_team_details(conn, second)[0]["id"]
    hand.set_project_owner(conn, second, str(teammate))
    second_source = hand.add_source(conn, second, f"https://github.com/{REPO}", key="demo")
    first_source = hand.list_sources(conn, first)[0]["id"]
    assert work.owner_logins(conn, first) == ({"rani-p"}, "")
    assert work.owner_logins(conn, second) == ({"bayu-dev"}, "")
    assert work.owner_logins(conn) == ({"rani-p", "bayu-dev"}, "")

    answers = mock["github_answers"]
    for path in ("/issues/13/comments", "/pulls/13/comments"):
        answers[ROOT + path] = ([], None)
    other_pull = mock["pulls"][1]["pr"]
    other_pull["assignees"] = [{"login": "rani-p"}]
    run("pulls")
    issues = run("issues", 15)
    assert work.work_item_detail(conn, "demo", "PR", 12, project_key="DEMO")["item"]["turn_person_id"] == global_person
    assert work.work_item_detail(conn, "demo", "ISSUE", 2, project_key="SECOND")["item"]["turn_person_id"] == teammate
    # Work previously recorded under the default owner must disappear after an override.
    previous = conn.execute("SELECT * FROM work_item WHERE source_id = ? AND kind = 'PR' AND number = 12",
                            (first_source,)).fetchone()
    work.upsert_item(conn, dict(previous, source_id=second_source))
    assert {(item["source_id"], item["number"]) for item in work.my_prs(conn)["items"]} == {
        (first_source, 12), (first_source, 13), (second_source, 13)}
    for page, expected, unexpected in (
        ("/work/pulls?p=DEMO", "/work/pulls/demo/12?p=DEMO", "/work/pulls/demo/13?p=SECOND"),
        ("/work/pulls?p=SECOND", "/work/pulls/demo/13?p=SECOND", "/work/pulls/demo/12?p=SECOND"),
        ("/work/issues?p=SECOND", "/work/issues/demo/2?p=SECOND", "/work/issues/demo/1?p=DEMO"),
    ):
        html = client.get(page).text
        assert expected in html and unexpected not in html

    conn.executemany("INSERT INTO source_agent(source_id, mode) VALUES (?, 'AUTO')", [(first_source,), (second_source,)])
    tick = SimpleNamespace(conn=conn, now=WED)
    observed = {(sid, entry["pr"]["number"]): entry for sid in (first_source, second_source) for entry in mock["pulls"][:2]}
    assert {(item["source_id"], item["number"]) for item, _ in WorkTick.observed_items(tick, observed)} == {
        (first_source, 12), (second_source, 13)}
    assigned_pr = work.work_item_detail(conn, "demo", "PR", 13, project_key="DEMO")["item"]
    with pytest.raises(WriteRefused, match="outside the owner's work items"):
        write_item(conn, assigned_pr["id"])
    considered = []
    def consider(conn, now, *, item_ids):
        considered.extend((item["source_id"], item["number"]) for item_id in item_ids
                          if (item := work.agent_item(conn, item_id)))
        return []

    monkeypatch.setattr(queue, "candidates", consider)
    raw_issues = answers[ROOT + "/issues"][0]
    issue.run(tick, {(sid, raw["number"]): raw for sid in (first_source, second_source) for raw in raw_issues})
    assert considered == []  # First issue has an open closing PR. Second project's issues are only authored.
    raw_issues[1]["assignees"] = [{"login": "bayu-dev"}]
    issue.run(tick, {(sid, 2): raw_issues[1] for sid in (first_source, second_source)})
    assert considered == [(second_source, 2)]

    for pid, person, message in ((first, global_person, "First waits"), (first, teammate, "First other"),
                                 (second, teammate, "Second waits"), (second, global_person, "Second other")):
        records.insert(conn, "blocker", {"snapshot_id": issues.snapshot_id, "project_id": pid, "kind": "TASK_LATE",
                                        "subject_type": "HAND_TASK", "subject_key": message, "person_id": person,
                                        "since": WED.date().isoformat(), "detail": message})
    text, _ = digest.build(conn, issues.run_id, issues.snapshot_id,
                           [hand.get_project(conn, "DEMO"), hand.get_project(conn, "SECOND")], WED.date(), [], WED)
    assert "First waits" in text and "Second waits" in text
    assert "First other" not in text and "Second other" not in text
    hand.set_project_state(conn, second, "PAUSED")
    assert work.owner_logins(conn) == ({"rani-p"}, "")


def test_feeds_keep_fetched_comments_with_github_comment_counts(conn, source):
    mock, run, _, _ = source
    answers = mock["github_answers"]
    # Give the comments references that do not overlap with links from the PR body.
    mock["pulls"][0]["pr"]["body"] = answers[ROOT + "/pulls/12"][0]["body"] = "Closes #1"
    answers[ROOT + "/issues/1/comments"][0][0]["body"] = "Tracked in #2."
    answers[ROOT + "/pulls/12/comments"][0][0]["body"] = "Can this be clearer? See #4."
    issue_url = f"https://github.com/{REPO}/issues/1#issuecomment-43"
    pr_url = f"https://github.com/{REPO}/pull/12"
    expected_events = {
        ("ISSUE", 1): {("COMMENT", "comments:43", issue_url)},
        ("PR", 12): {("COMMENT", "comments:41", pr_url + "#issuecomment-41"),
                     ("REVIEW_COMMENT", "review_comments:42", pr_url + "#discussion_r42")},
    }
    expected_links = {
        ("ISSUE", 1, "ISSUE", 2, issue_url),
        ("PR", 12, "ISSUE", 2, pr_url + "#issuecomment-41"),
        ("PR", 12, "ISSUE", 4, pr_url + "#discussion_r42"),
    }

    for minute in (0, 30):
        run("issues", minute)
        pulls = run("pulls", minute + 15)
        saved = {(r["part"], r["number"]): json.loads(r["payload"]) for r in rows(conn, "github_input", pulls.snapshot_id)}
        assert saved["ISSUES", 2]["comments"] == 2
        non_owner_pr = saved["PULLS", 13]
        assert (non_owner_pr["pr"]["comments"], non_owner_pr["pr"]["review_comments"]) == (2, 3)
        assert not {"comments", "review_comments"} & non_owner_pr.keys()
        for (kind, number), expected in expected_events.items():
            detail = work.work_item_detail(conn, "demo", kind, number)
            assert {(e["kind"], e["github_id"], e["url"]) for e in detail["events"]
                    if e["kind"] in ("COMMENT", "REVIEW_COMMENT")} == expected
        assert expected_links <= {
            (r["from_kind"], r["from_number"], r["to_kind"], r["to_number"], r["src_url"])
            for r in rows(conn, "link", pulls.snapshot_id) if r["kind"] == "REFERENCES"
        }
        # Later comment polls return only changes since the previous observation.
        for path in ("/issues/1/comments", "/issues/12/comments", "/pulls/12/comments"):
            answers[ROOT + path] = ([], None)


def test_escalation_stales_on_deleted_input_and_work_remains_after_close(conn, source):
    mock, run, _, _ = source
    run()
    item = work.work_item_detail(conn, "demo", "PR", 12)
    event = next(e for e in item["events"] if e["kind"] == "REVIEW_COMMENT")
    conn.execute("INSERT INTO escalation(work_item_id, kind, question, context, recommended, created_at) "
                 "VALUES (?, 'QUESTION', 'Is this needed?', ?, 0, ?)",
                 (item["item"]["id"], json.dumps({"event_id": event["id"]}), WED.isoformat()))
    mock["github_answers"][ROOT + "/pulls/12/comments"] = ([], '"deleted"')
    mock["github_answers"][ROOT + "/pulls/comments/42"] = ({"message": "Not Found"}, None, 404)
    run("pulls", 15)
    item = work.work_item_detail(conn, "demo", "PR", 12)
    assert item["escalation"] is None and item["escalation_history"][0]["state"] == "STALE"
    assert any(e["github_id"] == event["github_id"] for e in item["events"])
    mock["pulls"][0]["pr"].update(state="closed", merged_at="2026-11-25T02:18:00Z", updated_at="2026-11-25T02:18:00Z")
    mock["github_answers"][ROOT + "/issues"][0][0]["state"] = "closed"
    run("pulls", 30)
    out = run("issues", 45)
    assert work.my_prs(conn)["items"][0]["state"] == "MERGED"
    assert work.my_issues(conn)["items"][0]["state"] == "CLOSED"
    assert "CLOSED" in {e["kind"] for e in work.work_item_detail(conn, "demo", "PR", 12)["events"]}
    assert not [r for r in rows(conn, "blocker", out.snapshot_id) if r["kind"] in ("LINK_OPEN", "CONFLICT")]
    data = work.graph_data(conn, "DEMO", "mine", False, False)
    drawing = layout(data["nodes"], data["links"])
    sid = item["item"]["source_id"]
    assert drawing.positions[sid, "ISSUE", 1][0] < drawing.positions[sid, "PR", 12][0]


def test_needs_you_counts_each_category(conn, source):
    mock, run, _, gate = source
    new_pr = {**mock["pulls"][0]["pr"], "number": 19, "html_url": f"https://github.com/{REPO}/pull/19",
              "requested_reviewers": [], "head": {"sha": "next", "ref": "topic"}, "body": "",
              "comments": 0, "review_comments": 0}
    review = {"id": 55, "state": "APPROVED", "commit_id": "next", "user": {"login": "bayu-dev"}}
    mock["pulls"].append({"pr": new_pr, "reviews": [review], "requests": [], "checks": "PASSING"})
    mock["checks"] = [{"status": "completed", "conclusion": "success"}]
    for path in ("/issues/19/timeline", "/issues/19/comments", "/pulls/19/comments"):
        mock["github_answers"][ROOT + path] = ([], None)
    run()
    pr = work.work_item_detail(conn, "demo", "PR", 19)
    assert pr["item"]["state"] == "NEW_INPUT"
    conn.execute("INSERT INTO work_control(source_id, kind, number, control, note, at) VALUES (?, 'PR', 19, 'DISMISS_INPUT', ?, ?)",
                 (pr["item"]["source_id"], str(next(e["id"] for e in pr["events"] if e["kind"] == "REVIEW")), WED.isoformat()))
    initial = work.work_item_detail(conn, "demo", "PR", 12)["item"]
    conn.execute("INSERT INTO escalation(work_item_id, kind, question, recommended, created_at) VALUES (?, 'UNSURE', ?, 0, ?)",
                 (initial["id"], "Which colour?", WED.isoformat()))
    run("pulls", 15)
    needs = work.needs_you(conn, "DEMO")
    assert needs["count"] == 4
    assert {entry["kind"] for entry in needs["items"]} == {"ESCALATION", "READY_TO_MERGE", "REVIEW_OWED", "GATE"}
    assert next(entry["gate"]["id"] for entry in needs["items"] if entry["kind"] == "GATE") == gate


def test_newer_live_links_replace_snapshot_links_including_empty_updates(conn, source):
    mock, run, _, _ = source
    snapshot = run().snapshot_id
    sid = work.my_prs(conn)["items"][0]["source_id"]
    keys = {(sid, "PR", 12)}
    current = rows(conn, "link", snapshot)
    assert any(link["kind"] == "CLOSES" for link in current)
    work.replace_links(conn, keys, [], "2026-11-25T03:00:00Z")
    data = work.graph_data(conn, "DEMO", "mine", True, False)
    assert not any(link["source"] in keys or link["target"] in keys for link in data["links"])
    assert any(link["kind"] == "CLOSES" for link in rows(conn, "link", snapshot))
    assert conn.execute("SELECT count(*) FROM work_link WHERE gone_at IS NOT NULL").fetchone()[0]

    # When the same timeline reports a later connection, it takes effect.
    timeline = mock["github_answers"][ROOT + "/issues/1/timeline"][0]
    timeline.append(dict(timeline[1], id=75))
    timeline.append(dict(timeline[1], id=76, source={"issue": {
        "html_url": "https://github.com/synthetic-neighbour/untracked/pull/9"}}))
    mock["github_answers"][ROOT + "/issues/1/timeline"] = timeline, '"reconnected"'
    snap = run("issues", 90).snapshot_id
    assert {(link["from_number"], link["to_number"]) for link in rows(conn, "link", snap)
            if link["kind"] == "CLOSES" and link["to_source_id"] is not None} == {(12, 1), (13, 1)}
    assert any(edge["kind"] == "CLOSES" and edge["source"][1] == "OUTSIDE" and edge["target"] == (sid, "ISSUE", 1)
               for edge in work.graph_data(conn)["links"])


def test_source_modes_and_controls_are_audited(conn, source):
    _, run, _, _ = source
    run()
    sid = work.my_prs(conn)["items"][0]["source_id"]
    conn.execute("INSERT INTO source_agent(source_id) VALUES (?)", (sid,))
    assert work.my_prs(conn)["items"][0]["agent_mode"] == "OFF"
    conn.execute("UPDATE source_agent SET mode = 'ASK' WHERE source_id = ?", (sid,))
    run("pulls", 15)
    assert work.my_prs(conn)["items"][0]["turn"] == "OWNER"  # Write credentials are absent.
    conn.execute("INSERT INTO work_control(source_id, kind, number, control, at) VALUES (?, 'PR', 12, 'PAUSED', ?)",
                 (sid, WED.isoformat()))
    run("pulls", 30)
    assert work.my_prs(conn)["items"][0]["turn"] == "OWNER"
    with pytest.raises(sqlite3.IntegrityError, match="append only"):
        conn.execute("DELETE FROM work_control")
    assert {row[0] for row in conn.execute("SELECT table_name FROM hand_change_log")} >= {"source_agent", "work_control"}


def test_program_link_wins_and_model_carries_quote(conn, source):
    _, run, pid, _ = source
    snap = run().snapshot_id
    sid = work.my_prs(conn)["items"][0]["source_id"]
    items = {}
    for table, kind in (("pr_state", "PR"), ("issue_state", "ISSUE")):
        for row in rows(conn, table, snap):
            saved = conn.execute("SELECT payload FROM github_input WHERE snapshot_id = ? AND source_id = ? AND number = ?",
                                 (snap, sid, row["number"])).fetchone()
            items[sid, kind, row["number"]] = {"row": row, "kind": kind, "payload": json.loads(saved[0])}
    facts = [{"kind": "link.stated", "subject_type": "pr", "subject_key": f"{sid}#12", "read_by": "MODEL",
              "project_id": pid, "value": json.dumps({"text": f"PR needs #{number} completed first."}),
              "quote": f"Wait for #{number} to finish.", **object_ref(sid, "PR", 12, items[sid, "PR", 12]["row"]["src_url"])}
             for number in (2, 3)]
    result = links.extract(items, {sid: {"project_id": pid, "github_repo": REPO}},
                           {pid: {"task_key_pattern": r"\b\d\.\d{3}\b", "branch_unit_pattern": "unit/<unit>"}}, facts)
    dependencies = {row["to_number"]: row for row in result.rows["link"] if row["kind"] == "DEPENDS_ON"}
    assert (dependencies[2]["read_by"], dependencies[3]["read_by"]) == ("PROGRAM", "MODEL")
    assert dependencies[3]["quote"] == facts[1]["quote"]
    fields = {"snapshot_id": snap, "kind": "REFERENCES", "from_source_id": sid, "from_kind": "PR",
              "from_number": 12, "to_source_id": sid, "to_kind": "ISSUE", "to_number": 4}
    with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
        conn.execute(f"INSERT INTO link({', '.join(fields)}) VALUES ({', '.join('?' for _ in fields)})", tuple(fields.values()))


PR = {"state": "OPEN", "review_state": "NONE", "checks_state": "NONE", "draft": False, "merge_status": "unknown",
      "approved_head": False, "ci_unread": False}
ISSUE = {"state": "open"}


def test_pr_merged():
    assert pr_state(dict(PR, state="MERGED"), escalations=[{"state": "OPEN"}]) == State("MERGED", "NOBODY")


def test_pr_closed():
    assert pr_state(dict(PR, state="CLOSED")) == State("CLOSED", "NOBODY")


def test_pr_needs_you():
    assert pr_state(PR, escalations=[{"state": "OPEN"}]) == State("NEEDS_YOU", "OWNER")


def test_pr_agent_working():
    assert pr_state(PR, actions=[{"ended_at": None, "result": None}], mode="AUTO") == State("AGENT_WORKING", "AGENT")


def test_pr_conflict():
    assert pr_state(dict(PR, merge_status="dirty"), mode="ASK") == State("CONFLICT", "AGENT")


def test_pr_new_input():
    event = {"id": 4, "kind": "REVIEW_COMMENT", "handled_by_action_id": None, "github_id": "comment-4"}
    assert pr_state(PR, events=[event], mode="AUTO") == State("NEW_INPUT", "AGENT")
    assert pr_state(PR, events=[event]) == State("NEW_INPUT", "OWNER")
    assert pr_state(PR, events=[event], control=controls([{"control": "DISMISS_INPUT", "note": "4"}])) == State("IDLE", "NOBODY")


def test_pr_checks_failing():
    assert pr_state(dict(PR, checks_state="FAILING")) == State("CHECKS_FAILING", "OWNER")


def test_pr_ready_to_merge():
    ready = dict(PR, review_state="APPROVED", approved_head=True, checks_state="PASSING", merge_status="clean")
    assert pr_state(ready) == State("READY_TO_MERGE", "OWNER")
    assert pr_state(dict(ready, approved_head=False)) == State("IDLE", "NOBODY")


def test_pr_waiting_review():
    for status in ("PENDING", "CHANGES_REQUESTED"):
        assert pr_state(dict(PR, review_state=status), reviews=[{"state": status, "reviewer_raw": "Alex"}]) == State("WAITING_REVIEW", "REVIEWER", "Alex")


def test_pr_draft():
    assert pr_state(dict(PR, draft=True)) == State("DRAFT", "OWNER")


def test_pr_idle():
    assert pr_state(PR) == State("IDLE", "NOBODY")


def test_issue_closed():
    assert issue_state({"state": "closed"}) == State("CLOSED", "NOBODY")


def test_issue_needs_you():
    assert issue_state(ISSUE, escalations=[{"state": "OPEN"}]) == State("NEEDS_YOU", "OWNER")


def test_issue_pr_open():
    assert issue_state(ISSUE, closing_pr=State("WAITING_REVIEW", "REVIEWER", "Alex")) == State("PR_OPEN", "REVIEWER", "Alex")


def test_issue_in_work():
    assert issue_state(ISSUE, in_work=True) == State("IN_WORK", "AGENT")


def test_issue_new():
    assert issue_state(ISSUE) == State("NEW", "OWNER")
    assert issue_state(ISSUE, mode="ASK") == State("NEW", "AGENT")


def test_issue_not_for_agent():
    assert issue_state(ISSUE, not_for_agent=True) == State("NOT_FOR_AGENT", "OWNER")


def test_paused():
    control = controls([{"control": "PAUSED"}, {"control": "DISMISS_INPUT", "note": "9"}])
    assert pr_state(dict(PR, merge_status="dirty"), control=control, mode="AUTO") == State("CONFLICT", "OWNER")
    assert issue_state(ISSUE, mode="ASK", control=control) == State("NEW", "OWNER")
    assert not controls([{"control": "PAUSED"}, {"control": "RESUMED"}])["paused"]
    assert controls([], paused=True)["paused"]


def test_owner_takes():
    control = controls([{"control": "OWNER_TAKES"}, {"control": "RESUMED"}])
    assert issue_state(ISSUE, control=control, mode="AUTO") == State("NOT_FOR_AGENT", "OWNER")
    assert not controls([{"control": "OWNER_TAKES"}, {"control": "HANDED_BACK"}])["owner_takes"]


def test_graph_layout_is_deterministic_and_svg_escapes():
    nodes = [{"id": i, "kind": kind, "repository": REPO, "number": i, "title": "<unsafe & title>", "state": status,
              "owner": i in (1, 4), "changed_at": date, "url": "javascript:alert(1)"}
             for i, kind, status, date in ((1, "PR", "OPEN", "2026-12-01"), (2, "ISSUE", "CLOSED", ""),
                                           (3, "ISSUE", "OPEN", ""), (4, "PR", "OPEN", "2026-11-30"))]
    edges = [{"source": start, "target": end, "kind": kind} for start, end, kind in
             ((1, 2, "CLOSES"), (2, 3, "PARENT_OF"), (3, 1, "DEPENDS_ON"))]
    drawing = layout(nodes, edges)
    assert drawing == layout(reversed(nodes), reversed(edges))
    assert drawing.positions[2][0] < drawing.positions[1][0]
    assert drawing.positions[2][0] < drawing.positions[3][0]
    assert drawing.positions[1][1] < drawing.positions[4][1]
    assert set(layout(nodes, edges[:2], selected=[1]).positions) == {1, 2}
    assert set(layout(nodes, edges, selected=[1], one_step=False).positions) == {1}
    svg = render_svg(nodes, edges, drawing)
    ElementTree.fromstring(svg)
    assert "&lt;unsafe &amp; title&gt;" in svg and "javascript:" not in svg
    assert all(edge["kind"] in svg for edge in edges)
    assert svg == render_svg(reversed(nodes), reversed(edges))


@pytest.mark.parametrize(("repo", "number", "visible"), [
    ("repo", 11, "repo#11"),
    ("widget-with-a-very-long-repository-name", 1234567890123456789, "widg…#1234567890123456789"),
])
def test_graph_node_keeps_item_number_and_full_accessible_label(repo, number, visible):
    repository = f"fixture-owner/{repo}"
    title = "A long title with <markup> & more text"
    node = {"id": 1, "kind": "PR", "repository": repository, "number": number, "title": title,
            "url": f"https://github.com/{repository}/pull/{number}"}

    root = ElementTree.fromstring(render_svg([node], []))
    link = root.find("{*}a")
    group = link.find("{*}g")
    first_line, title_line = group.findall("{*}text")
    assert first_line.text == visible
    assert title_line.text == title[:24] + "…"
    assert title_line.attrib["clip-path"] == "url(#work-graph-label)"
    assert link.attrib["aria-label"] == group.findtext("{*}title") == f"{repository}#{number} · {title}"
