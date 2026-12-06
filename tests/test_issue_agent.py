"""Issue agent service with a stub editor and GitHub transport."""

import json
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from pmd.data import hand, work
from pmd.model import cli, editor
from pmd.sources.git import GitError
from pmd.sources.github import ReadOnlyGitHub
from pmd.work import loop, queue
from pmd.work.actions import issue, plan
from pmd.work.service import AgentService
from pmd.work.tree import WorkTree

from .conftest import NOW, post
from .fixtures import git, make_repo

REPO = "invented-issues/fixture"
API = f"/repos/{REPO}"
HEAD = "pmd/41-adjust-the-example"
ISSUE_URL = f"https://github.com/{REPO}/issues/41"
PLACEHOLDER = "example-placeholder"


@pytest.fixture
def issue_feed(config, conn, monkeypatch, request):
    config = replace(config, git_name="Fixture Owner", git_email="fixture@example.invalid")
    project = hand.create_project(conn, "ISSUE", "Issue fixture")
    source = hand.add_source(conn, project, f"https://github.com/{REPO}", key="fixture", role="CODE")
    hand.set_setting(conn, "work_login", "fixture-owner")
    folder = config.data_dir / "secrets"
    folder.mkdir(mode=0o700)
    for name in ("github-token", "github-write-token"):
        path = folder / name
        path.touch(mode=0o600)
        path.write_text(PLACEHOLDER, encoding="utf-8")
    person = {"login": "fixture-owner"}
    author = {"login": getattr(request, "param", person["login"])}
    comments = [] if author == person else [
        dict(id=1, user={"login": "fixture-commenter"}, body="An example from the fixture.",
             html_url=ISSUE_URL + "#issuecomment-1", created_at=NOW.isoformat()),
        dict(id=2, user=person, body="Owner's note", html_url=ISSUE_URL + "#issuecomment-2", created_at=NOW.isoformat()),
    ]
    raw_issue = dict(number=41, title="Adjust the example", body="Use the new value.", state="open", user=author,
                 assignees=[person], html_url=ISSUE_URL, updated_at=NOW.isoformat(), comments=len(comments))
    posts, pulls = [], []
    remote = {}

    def get(request):
        assert request.method == "GET"
        path = request.url.path
        if path == "/user":
            return httpx.Response(200, json=person)
        if path == API:
            return httpx.Response(200, json={"default_branch": "main"})
        if path == f"{API}/issues":
            assert request.url.params["assignee"] == person["login"]
            return httpx.Response(200, json=[raw_issue])
        if path == f"{API}/issues/41":
            return httpx.Response(200, json=raw_issue)
        if path == f"{API}/issues/41/comments":
            return httpx.Response(200, json=comments)
        if path == f"{API}/pulls":
            return httpx.Response(200, json=pulls)
        if path == f"{API}/pulls/55":
            return httpx.Response(200, json=pulls[0])
        if path == f"{API}/branches/main":
            return httpx.Response(200, json={"commit": {"sha": "fixture-base"}})
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"check_runs": []})
        if path.endswith("/status"):
            return httpx.Response(200, json={"statuses": []})
        assert path in {f"{API}/issues/41/{name}" for name in ("timeline", "sub_issues")} or path.endswith(
            ("/55/comments", "/55/reviews", "/55/timeline"))
        return httpx.Response(200, json=[])

    def write(request):
        assert request.method == "POST"
        posts.append((request.url.path, json.loads(request.content)))
        if request.url.path == f"{API}/issues/41/comments":
            return httpx.Response(201, json={"html_url": ISSUE_URL + "#issuecomment-1"})
        body = posts[-1][1]
        sha = git(remote["path"], "rev-parse", f"refs/heads/{body['head']}").strip()
        pull = {
            "number": 55, "state": "open", "draft": True, "user": person, "title": body["title"],
            "comments": 0, "review_comments": 0, "mergeable": True, "mergeable_state": "clean",
            "body": body["body"], "html_url": f"https://github.com/{REPO}/pull/55",
            "head": {"ref": body["head"], "sha": sha, "repo": {"full_name": REPO}},
            "base": {"ref": body["base"], "repo": {"full_name": REPO}},
        }
        pulls.append(pull)
        return httpx.Response(201, json=pull, headers={"github-authentication-token-expiration": "2027-01-15 13:00:00 UTC"})

    def tree(settings, item, **kwargs):
        return WorkTree(settings, item, remote_path=remote["path"], **kwargs)

    now = NOW

    def factory(token, log):
        return ReadOnlyGitHub(token, log=log, transport=httpx.MockTransport(get))

    service = AgentService(conn, config, factory, lambda: now, Event())

    def poll(minutes):
        nonlocal now
        now = NOW + timedelta(minutes=minutes)
        service.cycle(model=None, transport=httpx.MockTransport(write), tree_factory=tree)
        assert not work.setting(conn, "agent_service_error")

    try:
        yield source, posts, remote, poll
    finally:
        service.close()


@pytest.mark.parametrize("mode", ("AUTO", "ASK"))
def test_issue_plan_then_approved_work_opens_draft(conn, client, tmp_path, monkeypatch, issue_feed, mode):
    hand.set_setting(conn, "agent_provider", "claude")
    hand.set_setting(conn, "agent_model", "")
    source, requests, remote, poll = issue_feed
    hand.save_source_agent(conn, source, {"mode": mode, "confirm": "1", "check_command": "test -s example.txt"})
    seed = make_repo(tmp_path / "issue-seed", {"example.txt": "old\n"})
    remote["path"] = tmp_path / "issue.git"
    git(seed, "clone", "--bare", "--no-local", str(seed), str(remote["path"]))
    calls = []

    def model(prompt, schema, *, cwd, tools, **kwargs):
        inputs = json.loads((cwd / ".pmd-input" / "action.json").read_text())
        assert inputs["number"] == 41 and inputs["files" if not calls else "allowed_files"] == ["example.txt"]
        calls.append(tools)
        result = dict(outcome="CHANGED", summary="Adjust example", inputs=[], conflicts=[], doubts=[])
        if tools == "Read,Glob,Grep":
            assert (cwd / "example.txt").read_text() == "old\n"
            result["plan"] = {"steps": ["Write the new value"], "files": ["example.txt"], "check": "Read the file", "size": "S"}
        else:
            assert (cwd / "example.txt").read_text() == "old\n"
            expected = "Write the edited value" if mode == "ASK" else "Write the new value"
            assert inputs["plan"]["steps"] == [expected]
            (cwd / "example.txt").write_text("new\n", encoding="utf-8")
        return cli.CliResult(result, cost=0.1, seconds=0.25)

    monkeypatch.setattr(cli, "call", model)
    poll(0)
    row = conn.execute("SELECT * FROM escalation WHERE state = 'OPEN'").fetchone()
    action = conn.execute("SELECT result, summary FROM agent_action ORDER BY id DESC LIMIT 1").fetchone()
    assert row and row["kind"] == "PLAN" and calls == ["Read,Glob,Grep"] and not requests, tuple(action) if action else None
    assert not git(remote["path"], "branch", "--list", HEAD).strip()
    fields = {"choice": "Approve"}
    if mode == "ASK":
        fields = {"choice": "Change the plan: …", "draft": row["prepared"].replace("new value", "edited value")}
    assert "Answer saved." in post(client, f"/work/escalations/{row['id']}/answer", fields).text
    poll(15)
    if mode == "ASK":
        prepare = conn.execute("SELECT * FROM escalation WHERE state = 'OPEN'").fetchone()
        assert prepare["kind"] == "APPROVE_PUSH" and not requests
        assert not git(remote["path"], "branch", "--list", HEAD).strip()
        assert "Answer saved." in post(client, f"/work/escalations/{prepare['id']}/answer", {"choice": "Push"}).text
        poll(30)
    assert calls == ["Read,Glob,Grep", "Read,Glob,Grep,Edit,Write"]
    assert git(remote["path"], "show", f"refs/heads/{HEAD}:example.txt") == "new\n"
    assert git(remote["path"], "show", "refs/heads/main:example.txt") == "old\n"
    [(path, request)] = requests
    assert path == f"{API}/pulls" and request["head"] == HEAD and request["base"] == "main"
    assert request["draft"] is True and request["body"].endswith("Closes #41\n\nOpened by PMD agent")
    assert "Read the file" in request["body"]
    assert conn.execute("SELECT state FROM work_item WHERE kind = 'PR' AND number = 55").fetchone()[0] == "DRAFT"
    assert "Present · expires 2027-01-15" in client.get("/settings/agent").text
    poll(45)
    assert len(requests) == 1
    assert conn.execute("SELECT state FROM work_item WHERE kind = 'ISSUE'").fetchone()[0] == "PR_OPEN"


@pytest.mark.parametrize("issue_feed", ["fixture-reporter"], indirect=True)
@pytest.mark.parametrize("prior_card", [False, True])
def test_service_plans_issue_from_any_author(conn, tmp_path, monkeypatch, issue_feed, prior_card):
    hand.set_setting(conn, "agent_provider", "claude")
    source, requests, remote, poll = issue_feed
    remote["path"] = tmp_path
    settings = {"mode": "AUTO", "confirm": "1"}
    if prior_card:
        poll(0)
        item = work.my_issues(conn)["items"][0]
        conn.execute("""
            INSERT INTO escalation(work_item_id, kind, rule, question, recommended, created_at)
            VALUES (?, 'RULE', 'R-W6 case 4', 'Should I work on this issue?', 0, ?)
        """, (item["id"], work.stamp(NOW)))
        # The next service read replaces the legacy trust policy.
    hand.save_source_agent(conn, source, settings)

    def prepare_issue(tree, base):
        tree.path.mkdir(parents=True, exist_ok=True)
        tree.item.update(base=base, head_sha="1" * 40)
        return tree.item["head_sha"]

    def model(prompt, schema, *, cwd, **kwargs):
        inputs = json.loads((cwd / ".pmd-input" / "action.json").read_text())
        assert inputs["number"] == 41
        assert [comment["body"] for comment in inputs["comments"]] == ["An example from the fixture.", "Owner's note"]
        return cli.CliResult({
            "outcome": "CHANGED", "summary": "Adjust example", "inputs": [], "conflicts": [], "doubts": [],
            "plan": {"steps": ["Write the new value"], "files": ["example.txt"], "check": "Read the file", "size": "S"},
        })

    monkeypatch.setattr(WorkTree, "prepare_issue", prepare_issue)
    monkeypatch.setattr(WorkTree, "visible_files", lambda self: {"example.txt"})
    monkeypatch.setattr(WorkTree, "changed_paths", lambda self: set())
    monkeypatch.setattr(WorkTree, "head", lambda self: self.item["head_sha"])
    monkeypatch.setattr(cli, "call", model)
    poll(15)
    assert tuple(conn.execute("SELECT kind, model_asked FROM agent_action ORDER BY id DESC").fetchone()) == ("PLAN_ISSUE", 1)
    assert conn.execute("SELECT kind FROM escalation WHERE state = 'OPEN'").fetchone()[0] == "PLAN"
    assert [row[0] for row in conn.execute("SELECT state FROM escalation WHERE rule = 'R-W6 case 4'")] == (
        ["STALE"] if prior_card else [])
    assert not requests


@pytest.mark.parametrize("kind", ("PLAN_ISSUE", "WORK_ISSUE"))
def test_issue_doubt_still_escalates(config, conn, issue_feed, kind):
    source, posts, _, poll = issue_feed
    poll(0)
    item_id = conn.execute("SELECT id FROM work_item WHERE source_id = ? AND kind = 'ISSUE'", (source,)).fetchone()[0]
    item = work.agent_item(conn, item_id, include_off=True)
    tick = loop.WorkTick(conn, config, None, NOW, None)
    action_id = tick.action(item, kind)
    tick.start_artifacts(action_id)
    attempt = issue.IssueAttempt(tick, action_id, item, [], kind)
    parsed = editor.parse(dict(outcome="UNSURE", summary="Choose a label", inputs=[], conflicts=[],
                               doubts=[dict(about="the label", options=["Brief", "Clear"], recommended=1)]))
    if kind == "PLAN_ISSUE":
        attempt.tree = SimpleNamespace(changed_paths=set, head=lambda: item["head_sha"])
        attempt.propose(parsed)
    else:
        attempt.validate(parsed, None)
    card = conn.execute("SELECT kind, rule, question FROM escalation WHERE action_id = ?", (action_id,)).fetchone()
    assert tuple(card) == ("UNSURE", "R-W6 case 1", "the label")
    assert tick._action_row(action_id)["result"] == "ESCALATED"
    assert not posts


def test_new_issue_in_off_source_gets_no_plan(conn, issue_feed):
    _, requests, _, poll = issue_feed
    poll(0)
    assert conn.execute("SELECT state FROM work_item WHERE kind = 'ISSUE'").fetchone()[0] == "NEW"
    assert not conn.execute("SELECT 1 FROM agent_action").fetchone() and not requests


@pytest.mark.parametrize("prior_tries", (0, 2))
def test_plan_approval_can_run_at_the_limit_and_automatic_retries_stay_limited(
        conn, client, tmp_path, monkeypatch, issue_feed, prior_tries):
    hand.set_setting(conn, "agent_provider", "claude")
    source, requests, remote, poll = issue_feed
    hand.save_source_agent(conn, source, {"mode": "AUTO", "confirm": "1"})
    remote["path"] = tmp_path
    work_calls = []

    def prepare_issue(tree, base):
        tree.path.mkdir(parents=True, exist_ok=True)
        tree.item.update(base=base, head_sha="1" * 40)
        return tree.item["head_sha"]

    def model(prompt, schema, *, cwd, tools, **kwargs):
        if tools == "Read,Glob,Grep":
            return cli.CliResult({
                "outcome": "CHANGED", "summary": "Adjust example", "inputs": [], "conflicts": [], "doubts": [],
                "plan": {"steps": ["Write the new value"], "files": ["example.txt"], "check": "Read the file", "size": "S"},
            })
        inputs = json.loads((cwd / ".pmd-input" / "action.json").read_text())
        work_calls.append(inputs["plan"]["steps"])
        raise GitError("The example model call was interrupted.")

    monkeypatch.setattr(WorkTree, "prepare_issue", prepare_issue)
    monkeypatch.setattr(WorkTree, "visible_files", lambda self: {"example.txt"})
    monkeypatch.setattr(WorkTree, "changed_paths", lambda self: set())
    monkeypatch.setattr(WorkTree, "head", lambda self: self.item["head_sha"])
    monkeypatch.setattr(cli, "call", model)
    poll(0)
    escalation = conn.execute("SELECT id, work_item_id, kind FROM escalation").fetchone()
    assert escalation["kind"] == "PLAN"
    item = work.agent_item(conn, escalation["work_item_id"])
    conn.executemany("""
        INSERT INTO agent_action (work_item_id, kind, started_at, ended_at, result, model_asked)
        VALUES (?, 'WORK_ISSUE', ?, ?, 'FAILED', 1)
    """, [(item["id"], work.stamp(NOW), work.stamp(NOW))] * prior_tries)
    assert "Answer saved." in post(client, f"/work/escalations/{escalation['id']}/answer", {"choice": "Approve"}).text
    poll(15)
    assert work_calls == [["Write the new value"]]
    assert queue.attempts(conn, item, "WORK_ISSUE", NOW) == prior_tries + 1

    if prior_tries == 0:
        poll(30)
        assert work_calls == [["Write the new value"]] * 2
    poll(45)
    assert len(work_calls) == (2 if prior_tries == 0 else 1)
    assert queue.attempts(conn, item, "WORK_ISSUE", NOW) == max(2, prior_tries + 1)
    assert tuple(conn.execute("SELECT kind, rule FROM escalation WHERE state = 'OPEN'").fetchone()) == ("CHECKS", "R-W8")
    assert not requests


def test_close_answer_posts_marked_comment_and_leaves_issue_open(conn, client, issue_feed):
    source, requests, _, poll = issue_feed
    poll(0)
    hand.save_source_agent(conn, source, {"mode": "ASK", "confirm": "1"})
    item_id = conn.execute("SELECT id FROM work_item WHERE kind = 'ISSUE'").fetchone()[0]
    escalation = conn.execute("""
        INSERT INTO escalation(work_item_id, kind, question, options, recommended, prepared, created_at)
        VALUES (?, 'CLOSE', 'Post a comment?', '["Post it","Keep it open"]', 0, 'Already resolved.', ?) RETURNING id
    """, (item_id, NOW.isoformat())).fetchone()[0]
    assert "Answer saved." in post(client, f"/work/escalations/{escalation}/answer",
                                  {"choice": "Post it", "draft": "Verified, already resolved."}).text
    poll(15)
    poll(30)
    assert requests == [(f"{API}/issues/41/comments", {"body": "PMD agent: Verified, already resolved."})]
    assert tuple(conn.execute("SELECT github_state, state FROM work_item").fetchone()) == ("OPEN", "NOT_FOR_AGENT")


@pytest.mark.parametrize(("files", "size", "expected"), [
    ([".github/workflows/fixture.yml"], "S", "protected paths"),
    (["example.txt"], "L", "size or changed-file limit"),
    (["one.txt", "two.txt"], "M", "size or changed-file limit"),
    (["../example.txt"], "S", "repository-relative"),
])
def test_plan_cannot_include_protected_files_or_exceed_limits(files, size, expected):
    proposed = editor.Plan(steps=["Change one example"], files=files, check="Read the file", size=size)
    assert expected in plan.rule(proposed, {"protected_paths": "[]", "max_files": 1})


def test_planner_supplies_read_tools_to_restricted_cli(config, tmp_path, monkeypatch):
    def call(prompt, schema, *, tools, **kwargs):
        command = cli.build_command(prompt, schema, tools=tools, model=None, budget_usd=1)
        assert "--restricted" in command and command[command.index("--tools") + 1] == "Read,Glob,Grep"
        return cli.CliResult({"outcome": "NO_CHANGE"})

    monkeypatch.setattr(cli, "call", call)
    assert plan.act(None, {}, config=config, cwd=tmp_path, timeout=10, budget_usd=1,
                    provider="claude", model_name=None, effort=None).data == {"outcome": "NO_CHANGE"}
