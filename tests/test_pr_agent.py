"""Phase 6, with invented GitHub responses, a bare remote, and a stub editor."""

import json
import signal
import subprocess
import time
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from pmd.cli import doctor_checks
from pmd.data import db, hand, work
from pmd.model import cli, codex_editor, editor
from pmd.sources.git import GitError
from pmd.work import queue
from pmd.work.actions import issue
from pmd.sources.github import ReadOnlyGitHub
from pmd.work import decide, loop
from pmd.work.actions import checks
from pmd.work.service import AgentService, run_service
from pmd.work.tree import BranchRefused, WorkTree
from pmd.work.writer import GitHubWriter, WriteRefused

from .conftest import NOW
from .fixtures import commit, git, make_repo

REPO = "invented-agent/fixture"
API = f"/repos/{REPO}"
BRANCH = "owner/topic"
PR_URL = f"https://github.com/{REPO}/pull/12"
STAMP = work.stamp(NOW)
WRITE_PLACEHOLDER = "example-placeholder"
INSTRUCTIONS = {"CLAUDE.md": "first\n", "sub/AGENTS.md": "second\n",
                "sub/.claude/settings.json": "{}\n", ".kiro/example.md": "third\n"}


def report(*, outcome="CHANGED", inputs=None, conflicts=None, doubts=None):
    return cli.CliResult(dict(outcome=outcome, summary="Address the pull request", inputs=inputs or [],
                              conflicts=conflicts or [], doubts=doubts or []), cost=0.1, seconds=0.25)


class AgentFixture:
    def __init__(self, config, conn):
        self.config = replace(config, git_name="PMD Fixture", git_email="fixture@example.invalid")
        self.conn = conn
        self.pid = hand.create_project(conn, "AGENT", "Agent fixture")
        self.sid = hand.add_source(conn, self.pid, f"https://github.com/{REPO}", key="fixture")
        hand.set_setting(conn, "work_login", "fixture-owner")
        hand.set_project_team(conn, self.pid, "Reviewer")
        reviewer = conn.execute("SELECT id FROM person WHERE display_name = 'Reviewer'").fetchone()[0]
        hand.add_alias(conn, reviewer, "GITHUB", "fixture-reviewer")
        conn.execute("INSERT INTO source_agent (source_id, mode) VALUES (?, 'AUTO')", (self.sid,))
        token_file = config.data_dir / "secrets" / "github-write-token"
        token_file.parent.mkdir(mode=0o700)
        token_file.touch(mode=0o600)
        token_file.write_text(WRITE_PLACEHOLDER)
        self.number = 12
        self.sha = "1" * 40
        self.remote = None
        self.topic = None
        self.protected = False
        self.default_branch = "main"
        self.requests = []
        self.posts = []
        self.writes = []
        self.write_status = {}
        self.reviews = []
        self.branch_bases = []
        self.comments = []
        self.pr_comments = []
        self.pr = {
            "number": 12, "title": "Fixture", "body": "Change the example result", "state": "open",
            "comments": 0, "review_comments": 0,
            "user": {"login": "fixture-owner"}, "head": {"ref": BRANCH, "sha": self.sha, "repo": {"full_name": REPO}},
            "base": {"ref": "main", "repo": {"full_name": REPO}}, "html_url": PR_URL,
            "mergeable": True, "mergeable_state": "clean", "created_at": STAMP, "updated_at": STAMP,
        }
        self.item_id = self.observe()

    def observe(self, *, checks_state="NONE"):
        row = dict(number=12, title="Fixture", src_url=PR_URL, state=self.pr["state"].upper(), head=self.pr["head"]["ref"],
                   head_sha=self.current_head(), base=self.pr["base"]["ref"], merge_status=self.pr["mergeable_state"],
                   checks_state=checks_state, review_state="NONE", draft=self.pr.get("draft", False), ci_unread=False)
        source = self.conn.execute("SELECT * FROM source WHERE id = ?", (self.sid,)).fetchone()
        work.update_item(self.conn, source, row, self.payload(), "PR", {"fixture-owner"}, [], STAMP)
        return self.conn.execute("SELECT id FROM work_item WHERE source_id = ? AND kind = 'PR'", (self.sid,)).fetchone()[0]

    def payload(self):
        head = dict(self.pr["head"], sha=self.current_head())
        return dict(pr=dict(self.pr, head=head, review_comments=len(self.comments), comments=len(self.pr_comments)),
                    review_comments=self.comments, comments=self.pr_comments, reviews=self.reviews)

    def approval(self, *, actor="fixture-reviewer", state="APPROVED", sha=None, minutes=-15):
        self.reviews.append({"id": 70 + len(self.reviews), "user": {"login": actor}, "state": state,
                             "commit_id": sha or self.current_head(), "submitted_at": work.stamp(NOW + timedelta(minutes=minutes))})
        self.observe()

    def current_head(self):
        return git(self.remote, "rev-parse", "refs/heads/" + self.pr["head"]["ref"]).strip() if self.remote else self.sha

    def local_remote(self, root, *, conflicts=False, base_changes=None):
        seed = make_repo(root / "seed", {"item.txt": "original\n", **INSTRUCTIONS})
        self.topic = root / "owner-topic"
        git(seed, "worktree", "add", "-b", BRANCH, str(self.topic))
        commit(self.topic, {"item.txt": "owner\n"}, "Owner's first change")
        if conflicts:
            commit(seed, {"item.txt": "base\n", **(base_changes or {})}, "Base change")
            self.pr.update(mergeable=False, mergeable_state="dirty")
        self.remote = root / "fixture.git"
        git(seed, "clone", "--bare", "--no-local", str(seed), str(self.remote))
        self.observe()

    def review(self, actor="fixture-reviewer", body="Use a clearer value", *, comment_id=51, minutes=0, **fields):
        self.comments.append(dict(id=comment_id, user={"login": actor}, body=body, path="item.txt", line=1,
                                  html_url=f"{PR_URL}#discussion_r{comment_id}",
                                  pull_request_url=f"https://api.github.com{API}/pulls/12",
                                  created_at=work.stamp(NOW + timedelta(minutes=minutes)), **fields))
        self.observe()
        return self.conn.execute("SELECT id FROM work_event WHERE github_id = ?", (f"review_comments:{comment_id}",)).fetchone()[0]

    def comment(self, actor, body, *, comment_id, minutes=0):
        self.pr_comments.append(dict(id=comment_id, user={"login": actor}, body=body,
                                     html_url=f"{PR_URL}#issuecomment-{comment_id}",
                                     created_at=work.stamp(NOW + timedelta(minutes=minutes))))
        self.observe()
        return self.conn.execute("SELECT id FROM work_event WHERE github_id = ?", (f"comments:{comment_id}",)).fetchone()[0]

    def handle_read(self, request):
        assert request.url.host == "api.github.com" and request.method == "GET"
        path = unquote(request.url.path)
        self.requests.append(path)
        if path == API:
            value = {"default_branch": self.default_branch}
        elif path == f"{API}/branches/{self.pr['head']['ref']}":
            value = {"protected": self.protected, "name": self.pr["head"]["ref"], "commit": {"sha": self.current_head()}}
        elif path == f"{API}/pulls/12":
            value = self.payload()["pr"]
        elif path.startswith(f"{API}/pulls/comments/"):
            value = next(comment for comment in self.comments if comment["id"] == int(path.rsplit("/", 1)[1]))
        elif path.endswith("/check-runs"):
            value = {"total_count": 1, "check_runs": [
                {"name": "fixture-check", "conclusion": "failure", "output": {"summary": "Expected clearer value"}}]}
        elif path.endswith("/status"):
            value = {"statuses": []}
        elif path in (f"{API}/pulls/12/comments", f"{API}/issues/12/comments"):
            value = []
        elif path == f"{API}/pulls":
            assert request.url.params["state"] == "all" and request.url.params["base"] == self.pr["head"]["ref"]
            value = self.branch_bases
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=value)

    def handle_post(self, request):
        assert request.url.host == "api.github.com"
        assert request.headers["authorization"] == f"Bearer {WRITE_PLACEHOLDER}"
        path = request.url.path
        data = json.loads(request.content) if request.content else None
        self.writes.append((request.method, path, data))
        if request.method == "POST":
            self.posts.append((path, data))
        if status := self.write_status.get(path):
            return httpx.Response(status, json={"message": "Fixture request refused"})
        if path.endswith("/update-branch"):
            return httpx.Response(202)
        if path.endswith("/merge"):
            return httpx.Response(200, json={"merged": True})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(201, json={"html_url": f"{PR_URL}#comment-{len(self.posts)}"})

    def factory(self, token, log):
        return ReadOnlyGitHub(token, log=log, transport=httpx.MockTransport(self.handle_read))

    def tree(self, config, item, **kwargs):
        return WorkTree(config, item, remote_path=self.remote, **kwargs)

    def tick(self, model, *, minutes=0):
        result = loop.run_tick(self.conn, self.config, None, now=NOW + timedelta(minutes=minutes),
                               observed={(self.sid, 12): self.payload()}, github_factory=self.factory, model=model,
                               transport=httpx.MockTransport(self.handle_post), tree_factory=self.tree)
        assert result == "", result

    def mode(self, mode):
        self.conn.execute("UPDATE source_agent SET mode = ? WHERE source_id = ?", (mode, self.sid))

    def action(self):
        return dict(self.conn.execute("SELECT * FROM agent_action ORDER BY id DESC LIMIT 1").fetchone())

    def escalation(self):
        return dict(self.conn.execute("SELECT * FROM escalation ORDER BY id DESC LIMIT 1").fetchone())

    def answer(self, choice, text=""):
        self.conn.execute("INSERT INTO escalation_answer(escalation_id, choice, text, at) VALUES (?, ?, ?, ?)",
                          (self.escalation()["id"], choice, text, STAMP))
        return tuple(self.conn.execute("SELECT * FROM escalation_answer").fetchone())


@pytest.fixture
def agent(config, conn):
    return AgentFixture(config, conn)


@pytest.fixture
def remote_agent(agent, tmp_path):
    agent.local_remote(tmp_path)
    return agent


@pytest.fixture
def review_attempt_agent(agent, monkeypatch):
    agent.review()
    monkeypatch.setattr(WorkTree, "prepare", lambda self: None)
    monkeypatch.setattr(WorkTree, "pr_files", lambda self: {"item.txt"})
    monkeypatch.setattr(WorkTree, "pr_diff", lambda self: "")
    return agent


def model_that_must_not_run(*args, **kwargs):
    pytest.fail("WK-4 ran before its rules passed")


def resolving_model(task, inputs, *, cwd, **kwargs):
    assert not any((cwd / path).exists() for path in INSTRUCTIONS)
    (cwd / "item.txt").write_text("base and owner\n")
    return report(conflicts=[{"path": "item.txt", "resolution": "BOTH", "why": "Keep both changes"}])


def editing_model(task, inputs, *, cwd, **kwargs):
    (cwd / "item.txt").write_text("clearer\n")
    return report(inputs=[{"event": event["event"], "how": "APPLIED", "reply": "Applied in"} for event in inputs.get("events", ())])


def test_write_client_only_permits_named_requests(agent):
    event_id = agent.review()
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action = tick.action(work.agent_item(agent.conn, agent.item_id), "APPLY_INPUT")
    writer = GitHubWriter(agent.conn, agent.config.data_dir, transport=httpx.MockTransport(agent.handle_post))
    for name in ("get", "post", "request", "put", "patch", "delete", "merge", "review", "approve", "edit"):
        assert not hasattr(writer, name)
    for operation in ("PATCH", "POST", "GET", "pulls/12/reviews", "issues/12", "git/refs/heads/main"):
        with pytest.raises(WriteRefused):
            writer._send(action, work.agent_item(agent.conn, agent.item_id), operation)
    for comment_id in (3, "51/replies", "https://outside.invalid/51"):
        with pytest.raises(WriteRefused):
            writer.reply(action, agent.item_id, comment_id, "PMD agent: Applied.")
    with pytest.raises(WriteRefused):
        writer.comment(action, agent.item_id, "Unmarked comment")
    with pytest.raises(WriteRefused):
        writer.open_draft(action, agent.item_id, head="pmd/12-fix", base="main", title="Work", body="Closes #12")
    assert agent.posts == []
    writer.reply(action, agent.item_id, 51, "PMD agent: Applied.")
    writer.comment(action, agent.item_id, "PMD agent: An update.")
    assert [path for path, _ in agent.posts] == [f"{API}/pulls/12/comments/51/replies", f"{API}/issues/12/comments"]
    assert event_id > 0
    agent.conn.execute("UPDATE work_item SET author_raw = 'someone-else' WHERE id = ?", (agent.item_id,))
    with pytest.raises(WriteRefused, match="owner"):
        writer.comment(action, agent.item_id, "PMD agent: Wrong owner.")
    agent.conn.execute("UPDATE work_item SET author_raw = 'fixture-owner' WHERE id = ?", (agent.item_id,))
    agent.conn.execute("UPDATE source SET github_repo = ? WHERE id = ?", ("//outside.invalid/repo", agent.sid))
    with pytest.raises(WriteRefused):
        writer.comment(action, agent.item_id, "PMD agent: Wrong host.")
    agent.conn.execute("UPDATE source SET github_repo = ? WHERE id = ?", (REPO, agent.sid))
    agent.mode("OFF")
    with pytest.raises(WriteRefused):
        writer.comment(action, agent.item_id, "PMD agent: Disabled source.")
    rows = [tuple(row) for row in agent.conn.execute("SELECT action_id, method, host, path, status FROM work_request")]
    assert rows == [(action, "POST", "api.github.com", path, 201) for path, _ in agent.posts]
    assert WRITE_PLACEHOLDER not in repr(rows)


def test_draft_writer_requires_owner_issue_prefix_and_closes(agent):
    owners, _ = work.owner_logins(agent.conn)
    source = agent.conn.execute("SELECT * FROM source WHERE id = ?", (agent.sid,)).fetchone()
    issue = dict(user={"login": "fixture-reviewer"}, assignees=[{"login": "fixture-owner"}], comments=0)
    work.update_item(agent.conn, source, dict(number=7, title="Issue", src_url="", state="OPEN"),
                     issue, "ISSUE", owners, [], STAMP)
    item_id = agent.conn.execute("SELECT id FROM work_item WHERE kind = 'ISSUE'").fetchone()[0]
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action = tick.action(work.agent_item(agent.conn, item_id), "OPEN_PR")
    writer = GitHubWriter(agent.conn, agent.config.data_dir, transport=httpx.MockTransport(agent.handle_post))
    args = dict(head="pmd/7-fix", base="main", title="Draft", body="Opened by PMD agent\nCloses #7")
    for bad in (dict(head="main"), dict(draft=False), dict(body="Closes #70"), dict(head="fork:pmd/7")):
        with pytest.raises(WriteRefused):
            writer.open_draft(action, item_id, **(args | bad))
    writer.open_draft(action, item_id, **args)
    assert agent.posts == [(f"{API}/pulls", args | {"draft": True})]


@pytest.mark.parametrize("status", [201, 422, None])
def test_applied_input_push_requests_review(agent, status):
    agent.review()
    for comment_id, actor in enumerate(("Fixture-Reviewer", "fixture-owner", "fixture-check[bot]",
                                       "fixture-requested", "fixture-second-reviewer"), 52):
        agent.comments.append(dict(agent.comments[0], id=comment_id, user={"login": actor}))
    agent.pr["requested_reviewers"] = [{"login": "Fixture-Requested"}]
    hand.save_source_agent(agent.conn, agent.sid, {"mode": "AUTO", "confirm": "1", "input_from": "ANYONE",
                                                  "rerequest_review": "0" if status is None else "1"})
    agent.observe()
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory,
                         transport=httpx.MockTransport(agent.handle_post))
    item = work.agent_item(agent.conn, agent.item_id)
    events = work.agent_events(agent.conn, item)
    action_id = tick.action(item, "APPLY_INPUT", [event for event in events if event["kind"] == "REVIEW_COMMENT"])
    folder = tick.start_artifacts(action_id)
    (folder / "output" / "checked.json").write_text(json.dumps({
        "allowed": ["item.txt"], "check_command": "", "check_network": 0,
    }))
    head = "2" * 40
    agent.conn.execute("UPDATE agent_action SET prepared_sha = ? WHERE id = ?", (head, action_id))
    tree = SimpleNamespace(diff=lambda end: ({"item.txt": 1}, b""), merge_parent=lambda end: None,
                           credential_diff=lambda end, **kw: b"", push=lambda *args, **kw: setattr(agent, "sha", head))
    path = f"{API}/pulls/12/requested_reviewers"
    if status == 422:
        agent.write_status[path] = status
    tick.deliver(item, agent.action(), tree)
    assert agent.action()["result"] == "PUSHED"
    assert agent.writes == ([] if status is None else [
        ("POST", path, {"reviewers": ["fixture-reviewer", "fixture-second-reviewer"]}),
    ])
    writes = [tuple(row) for row in agent.conn.execute("SELECT method, path, status FROM work_request WHERE method <> 'GET'")]
    assert writes == ([] if status is None else [("POST", path, status)])
    if status == 422:
        assert "Fixture request refused" in agent.action()["summary"]


@pytest.mark.parametrize("status", [202, 422])
def test_update_branch_uses_the_observed_sha_once_even_in_ask(agent, status):
    agent.mode("ASK")
    agent.pr["mergeable_state"] = "behind"
    agent.observe()
    path = f"{API}/pulls/12/update-branch"
    if status != 202:
        agent.write_status[path] = status
    agent.tick(model_that_must_not_run)
    agent.tick(model_that_must_not_run, minutes=1)
    action = agent.action()
    assert agent.writes == [("PUT", path, {"expected_head_sha": agent.sha})]
    assert (action["kind"], action["result"], action["provider"]) == (
        "UPDATE_BRANCH", "PUSHED" if status == 202 else "NO_CHANGE", "",
    )
    assert ("Asked GitHub to update the branch with " if status == 202 else "Fixture request refused") in action["summary"]
    assert [tuple(row) for row in agent.conn.execute("SELECT method, path, status FROM work_request")] == [
        ("PUT", path, status),
    ]
    assert not agent.conn.execute("SELECT 1 FROM escalation").fetchone()


@pytest.mark.parametrize("status,method", [("clean", "SQUASH"), ("unstable", "REBASE"), ("has_hooks", "MERGE")])
def test_merge_uses_the_observed_sha_and_method(agent, status, method):
    agent.conn.execute("UPDATE source_agent SET merge_approved = 1, merge_method = ?", (method,))
    agent.pr["mergeable_state"] = status
    agent.approval()
    agent.tick(model_that_must_not_run)
    agent.tick(model_that_must_not_run, minutes=1)
    path = f"{API}/pulls/12/merge"
    assert agent.writes == [("PUT", path, {"sha": agent.sha, "merge_method": method.lower()})]
    assert (agent.action()["kind"], agent.action()["result"], agent.action()["provider"]) == ("MERGE", "MERGED", "")
    assert [tuple(row) for row in agent.conn.execute("SELECT method, path, status FROM work_request")] == [
        ("PUT", path, 200),
    ]


@pytest.mark.parametrize("case", [
    "setting-off", "ask", "draft", "no-approval", "old-approval", "author-approved", "changes-requested",
    "blocked", "dirty", "behind", "not-mergeable", "excluded-base", "waiting", "escalation", "paused",
    "taken-over", "other-author", "fork", "closed", "stale-observation",
])
def test_merge_holds_until_every_requirement_is_met(agent, case, monkeypatch):
    agent.conn.execute("UPDATE source_agent SET merge_approved = ?", (case != "setting-off",))
    if case not in ("no-approval", "author-approved"):
        agent.approval(sha="0" * 40 if case == "old-approval" else None)
    if case == "author-approved":
        agent.approval(actor="fixture-owner")
    if case == "ask":
        agent.mode("ASK")
    if case == "draft":
        agent.pr["draft"] = True
    if case == "changes-requested":
        agent.pr["requested_reviewers"] = [{"login": "fixture-second-reviewer"}]
        agent.approval(actor="fixture-second-reviewer", state="CHANGES_REQUESTED")
    if case in ("blocked", "dirty", "behind"):
        agent.pr["mergeable_state"] = case
    if case == "dirty":
        monkeypatch.setattr(loop.WorkTick, "act", lambda *_: None)
    if case == "not-mergeable":
        agent.pr["mergeable"] = False
    if case == "excluded-base":
        agent.pr["base"]["ref"] = "release/fixture"
        agent.conn.execute("UPDATE source_agent SET merge_exclude_bases = ?", (json.dumps(["release/*"]),))
    if case == "waiting":
        agent.approval(actor="fixture-second-reviewer", minutes=-9)
    if case == "other-author":
        agent.pr["assignees"] = [{"login": "fixture-owner"}]
        agent.pr["user"]["login"] = "fixture-colleague"
    if case == "fork":
        agent.pr["head"]["repo"]["full_name"] = "fixture-colleague/fixture"
    if case == "closed":
        agent.pr["state"] = "closed"
    agent.observe()
    if case == "stale-observation":
        agent.reviews = []
    if case == "escalation":
        agent.conn.execute("""
            INSERT INTO escalation(work_item_id, kind, question, recommended, created_at)
            VALUES (?, 'UNSURE', 'Review fixture change?', 0, ?)
        """, (agent.item_id, STAMP))
    if case in ("paused", "taken-over"):
        item = work.agent_item(agent.conn, agent.item_id)
        hand.control_work(agent.conn, item, "PAUSED" if case == "paused" else "OWNER_TAKES")
    agent.tick(model_that_must_not_run)
    assert all(not path.endswith("/merge") for _, path, _ in agent.writes)
    if case == "behind":
        assert agent.action()["kind"] == "UPDATE_BRANCH"


@pytest.mark.parametrize("status", [405, 409, 422])
def test_merge_refusal_waits_for_a_changed_pr(agent, status):
    agent.conn.execute("UPDATE source_agent SET merge_approved = 1")
    agent.approval()
    path = f"{API}/pulls/12/merge"
    agent.write_status[path] = status
    agent.tick(model_that_must_not_run)
    agent.tick(model_that_must_not_run, minutes=1)
    assert len(agent.writes) == 1
    assert agent.action()["result"] == "NO_CHANGE"
    assert "Fixture request refused" in agent.action()["summary"]
    agent.pr["base"]["sha"] = "2" * 40
    agent.observe()
    del agent.write_status[path]
    agent.tick(model_that_must_not_run, minutes=2)
    assert len(agent.writes) == 2 and agent.action()["result"] == "MERGED"


@pytest.mark.parametrize("choice", ["Merge", "Not now", "Changed head"])
def test_ask_merge_uses_one_card_and_revalidates(agent, choice):
    agent.conn.execute("UPDATE source_agent SET merge_approved = 1, mode = 'ASK'")
    agent.approval()
    agent.tick(model_that_must_not_run)
    agent.tick(model_that_must_not_run, minutes=1)
    card = agent.escalation()
    assert (card["kind"], card["question"], json.loads(card["options"])) == (
        "APPROVE_MERGE", "Merge #12 into `main`?", ["Merge", "Not now"],
    )
    assert agent.conn.execute("SELECT count(*) FROM escalation").fetchone()[0] == 1
    assert not agent.writes
    hand.answer_escalation(agent.conn, work.agent_item(agent.conn, agent.item_id), card["id"],
                          "Merge" if choice == "Changed head" else choice)
    if choice == "Not now":
        assert agent.escalation()["state"] == "ANSWERED"
    if choice == "Changed head":
        agent.sha = "2" * 40
        agent.observe()
    agent.tick(model_that_must_not_run, minutes=2)
    agent.tick(model_that_must_not_run, minutes=3)
    assert agent.escalation()["state"] == ("STALE" if choice == "Changed head" else "ANSWERED")
    assert bool(agent.writes) == (choice == "Merge")
    if choice == "Merge":
        assert agent.action()["result"] == "MERGED"


@pytest.mark.parametrize("case", ["delete", "off", "default", "protected", "another-base", "moved"])
def test_delete_only_an_eligible_merged_head(agent, case, monkeypatch):
    agent.conn.execute("UPDATE source_agent SET merge_approved = 1, delete_branch = ?", (case != "off",))
    if case == "default":
        agent.default_branch = BRANCH
    if case == "protected":
        agent.protected = True
    if case == "another-base":
        agent.branch_bases = [{"number": 13, "base": {"ref": BRANCH, "repo": {"full_name": REPO}}}]
    if case == "moved":
        handle = agent.handle_post

        def move_branch(request):
            response = handle(request)
            agent.sha = "2" * 40
            return response

        monkeypatch.setattr(agent, "handle_post", move_branch)
    agent.approval()
    agent.tick(model_that_must_not_run)
    assert agent.action()["result"] == "MERGED"
    deletes = [write for write in agent.writes if write[0] == "DELETE"]
    path = f"{API}/git/refs/heads/{BRANCH}"
    assert deletes == ([("DELETE", path, None)] if case == "delete" else [])
    assert [tuple(row) for row in agent.conn.execute("SELECT path, status FROM work_request WHERE method = 'DELETE'")] == (
        [(path, 204)] if case == "delete" else []
    )


def test_merge_migration_keeps_action_escalation_and_request_history(config, monkeypatch):
    migrations = list(db.resources.files("pmd.data.migrations").iterdir())
    earlier = [path for path in migrations if path.name[:4] < "0017"]
    with monkeypatch.context() as patch:
        patch.setattr(db.resources, "files", lambda _: SimpleNamespace(iterdir=lambda: earlier))
        conn = db.open_store(config.db_path)
        agent = AgentFixture(config, conn)
        event_id = agent.review()
        action_id = conn.execute("""
            INSERT INTO agent_action(work_item_id, kind, started_at) VALUES (?, 'APPLY_INPUT', ?)
        """, (agent.item_id, STAMP)).lastrowid
        card_id = conn.execute("""
            INSERT INTO escalation(work_item_id, action_id, kind, question, recommended, created_at)
            VALUES (?, ?, 'QUESTION', 'Which example value?', 0, ?)
        """, (agent.item_id, action_id, STAMP)).lastrowid
        agent.answer("Send")
        reply_id = conn.execute("""
            INSERT INTO agent_action(work_item_id, kind, started_at, answers_escalation_id) VALUES (?, 'SEND_REPLY', ?, ?)
        """, (agent.item_id, STAMP, card_id)).lastrowid
        conn.execute("INSERT INTO work_reply(action_id, event_id, body) VALUES (?, ?, 'Use the example value.')",
                     (reply_id, event_id))
        work.mark_handled(conn, action_id, [event_id])
        work.log_request(conn, action_id=reply_id, method="POST", host="api.github.com", path=f"{API}/issues/12/comments",
                         status=201)

    try:
        assert db.migrate(conn) == [17, 18, 19, 20]
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT action_id FROM escalation").fetchone()[0] == action_id
        assert conn.execute("SELECT escalation_id FROM escalation_answer").fetchone()[0] == card_id
        assert conn.execute("SELECT answers_escalation_id FROM agent_action WHERE id = ?", (reply_id,)).fetchone()[0] == card_id
        assert conn.execute("SELECT handled_by_action_id FROM work_event WHERE id = ?", (event_id,)).fetchone()[0] == action_id
        assert conn.execute("SELECT action_id FROM work_reply").fetchone()[0] == reply_id
        assert conn.execute("SELECT action_id FROM work_request").fetchone()[0] == reply_id
        assert tuple(conn.execute("SELECT merge_approved, merge_method, merge_wait_minutes, rerequest_review FROM source_agent").fetchone()) == (
            0, "SQUASH", 10, 1,
        )
    finally:
        conn.close()


@pytest.mark.parametrize(("case", "expected"), [
    ("clean", "PUSHED"), ("markers", "UNSURE"), ("protected", "RULE"),
    ("large", "RULE"), ("doubt", "PUSHED"), ("protected-doubt", "RULE"),
    ("form", "UNSURE"), ("input-staged", "FAILED"),
])
def test_wk5_diffs_and_reports(remote_agent, case, expected):
    agent = remote_agent
    event_id = agent.review()
    original = agent.current_head()

    def model(task, inputs, *, cwd, **kwargs):
        path = cwd / "item.txt"
        path.write_text({"markers": "<<<<<<< here\n=======\n>>>>>>> there\n",
                         "large": "new text\n" * 201}.get(case, "changed\n"))
        if case in ("protected", "protected-doubt"):
            (cwd / "uv.lock").write_text("fixture\n")
        if case == "input-staged":
            folder = cwd / ".pmd-input"
            folder.mkdir(exist_ok=True)
            (folder / "stray").write_text("fixture")
            git(cwd, "add", "-f", "--sparse", ".pmd-input/stray")
        if case == "form":
            return cli.CliResult({"unexpected": True})
        part = {"event": str(event_id), "how": "APPLIED"}
        if case in ("doubt", "protected-doubt"):
            part.update(how="UNSURE", doubt="I used the shorter value")
        return report(outcome="UNSURE" if case == "protected-doubt" else "CHANGED", inputs=[part])

    agent.tick(model)
    action = agent.action()
    if expected == "PUSHED":
        assert action["result"] == expected, action
        assert agent.current_head() != original
        assert agent.posts[0][0] == f"{API}/pulls/12/comments/51/replies"
        if case == "doubt":
            link = f"https://github.com/{REPO}/commit/{action['pushed_sha']}"
            assert agent.posts[0][1]["body"] == (
                f"PMD agent: I applied this as follows, but I'm not sure: I used the shorter value. {link}. "
                "Reply here if it should be different."
            )
            assert not agent.conn.execute("SELECT 1 FROM escalation").fetchone()
        else:
            assert agent.posts[0][1]["body"].startswith("PMD agent: applied in ")
        assert agent.posts[1] == (f"{API}/pulls/12/requested_reviewers", {"reviewers": ["fixture-reviewer"]})
        assert PR_URL + "#discussion_r51" in git(agent.remote, "log", "-1", "--format=%B", BRANCH)
    else:
        assert agent.current_head() == original and agent.posts == []
        if expected == "FAILED":
            assert action["result"] == expected, action
        else:
            assert action["result"] == "ESCALATED", action
            escalation = agent.escalation()
            assert escalation["kind"] == expected
            options = json.loads(escalation["options"])
            assert options[escalation["recommended"]]
            if case in ("protected", "protected-doubt"):
                assert escalation["rule"] == "R-W6 case 2"
                assert "Go ahead" not in options


@pytest.mark.parametrize("mode", ("AUTO", "ASK"))
def test_report_doubts_post_after_push(remote_agent, mode):
    agent = remote_agent
    agent.mode(mode)
    agent.review()
    original = agent.current_head()

    def model(*args, **kwargs):
        result = editing_model(*args, **kwargs)
        result.data.update(outcome="UNSURE", doubts=[
            {"about": "the label", "options": ["Brief", "Clear"], "recommended": 1},
        ])
        return result

    agent.tick(model)
    if mode == "ASK":
        assert agent.action()["result"] == "PREPARED"
        assert agent.escalation()["kind"] == "APPROVE_PUSH"
        assert agent.current_head() == original and agent.posts == []
        agent.answer("Push")
        agent.tick(model_that_must_not_run, minutes=15)
    else:
        assert not agent.conn.execute("SELECT 1 FROM escalation").fetchone()
    action = agent.action()
    assert action["result"] == "PUSHED" and agent.current_head() == action["pushed_sha"] != original
    link = f"https://github.com/{REPO}/commit/{action['pushed_sha']}"
    assert agent.posts[:2] == [
        (f"{API}/pulls/12/comments/51/replies", {"body": f"PMD agent: Applied in {link}"}),
        (f"{API}/issues/12/comments", {"body": f'PMD agent: I wasn\'t sure about the label. I went with "Clear". '
         f"Other options: Brief. {link}. Reply here if one of the others is right."}),
    ]


@pytest.fixture
def unchanged_pr_tree(agent, monkeypatch):
    monkeypatch.setattr(WorkTree, "prepare", lambda self: None)
    monkeypatch.setattr(WorkTree, "pr_files", lambda self: {"item.txt"})
    monkeypatch.setattr(WorkTree, "pr_diff", lambda self: "")
    monkeypatch.setattr(WorkTree, "changed_paths", lambda self: set())
    monkeypatch.setattr(WorkTree, "markers", lambda self, paths: [])
    monkeypatch.setattr(WorkTree, "staged_paths", lambda self: set())
    monkeypatch.setattr(WorkTree, "merge_parent", lambda self: None)
    monkeypatch.setattr(WorkTree, "stage", lambda self: None)
    monkeypatch.setattr(WorkTree, "conflicts", lambda self: set())
    monkeypatch.setattr(WorkTree, "diff", lambda self: ({}, b""))
    monkeypatch.setattr(WorkTree, "credential_diff", lambda self, **kw: b"")
    monkeypatch.setattr(WorkTree, "unmodified_merge_paths", lambda self, entries: set())
    monkeypatch.setattr(WorkTree, "head", lambda self: agent.current_head())


def test_chat_answers_queued_messages_before_escalations_and_ignores_attempt_limit(agent, unchanged_pr_tree):
    agent.review(actor="fixture-outsider")
    agent.conn.execute("""
        INSERT INTO agent_action(work_item_id, kind, started_at, result, model_asked)
        VALUES (?, 'APPLY_INPUT', ?, 'FAILED', 1), (?, 'APPLY_INPUT', ?, 'FAILED', 1)
    """, (agent.item_id, STAMP, agent.item_id, STAMP))
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    tick.escalate(work.agent_item(agent.conn, agent.item_id), agent.action()["id"], "QUESTION", "Which label?")
    card_id = agent.escalation()["id"]
    agent.answer("I'll answer myself")
    work.add_chat_message(agent.conn, agent.item_id, "OWNER", "What changed?")
    original = agent.current_head()
    seen = []

    def model(task, inputs, **kwargs):
        assert "Answer the owner's latest message." in task
        seen.append(inputs)
        if len(seen) == 1:
            work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Why was it changed?")
        return cli.CliResult(dict(report(outcome="NO_CHANGE").data, reply=f"Example answer {len(seen)}"))

    candidate, = queue.candidates(agent.conn, NOW)
    assert candidate.kind == "CHAT" and candidate.take_slot and candidate.priority < decide.ORDER["ANSWER"]
    agent.tick(model)
    assert queue.candidates(agent.conn, NOW)[0].kind == "CHAT"
    agent.tick(model)
    agent.tick(model_that_must_not_run)
    assert [data["latest_owner_message"] for data in seen] == ["What changed?", "Why was it changed?"]
    assert seen[0]["title"] == agent.pr["title"] and seen[0]["description"] == agent.pr["body"]
    assert seen[0]["events"][0]["author"] == "fixture-outsider"
    assert seen[0]["escalations"] == ["Which label?"]
    assert [action["kind"] for action in seen[1]["recent_actions"]][:1] == ["CHAT"]
    assert {message["body"] for message in seen[1]["conversation"]} == {
        "What changed?", "Why was it changed?", "Example answer 1",
    }
    assert [tuple(row) for row in agent.conn.execute(
        "SELECT role, body FROM work_chat ORDER BY id"
    )] == [("OWNER", "What changed?"), ("OWNER", "Why was it changed?"),
           ("AGENT", "Example answer 1"), ("AGENT", "Example answer 2")]
    assert agent.conn.execute("SELECT state FROM escalation WHERE id = ?", (card_id,)).fetchone()[0] == "ANSWERED"
    assert agent.action()["result"] == "NO_CHANGE"
    assert tick.attempts(work.agent_item(agent.conn, agent.item_id), "CHAT") == 0
    assert agent.current_head() == original and agent.writes == []


@pytest.mark.parametrize("hold", ["paused", "off", "budget"])
def test_chat_stays_queued_when_held(agent, hold):
    work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Describe the fixture.")
    if hold == "off":
        agent.mode("OFF")
    elif hold == "paused":
        hand.control_work(agent.conn, work.agent_item(agent.conn, agent.item_id), "PAUSED", at=NOW)
    else:
        hand.set_setting(agent.conn, "agent_provider", "claude")
        hand.set_setting(agent.conn, "agent_action_budget_usd", "0")
    assert not any(c.take_slot for c in queue.candidates(agent.conn, NOW))
    agent.tick(model_that_must_not_run)
    assert work.pending_chat(agent.conn, agent.item_id)["body"] == "Describe the fixture."


@pytest.mark.parametrize(("mode", "case", "expected"), [
    ("AUTO", "oversized", "PUSHED"),
    ("AUTO", "protected", "ESCALATED"),
    ("AUTO", "credential", "ESCALATED"),
    ("AUTO", "check", "FAILED"),
    ("ASK", "oversized", "PREPARED"),
])
def test_chat_change_uses_validation_and_delivery(agent, monkeypatch, mode, case, expected):
    agent.mode(mode)
    original = agent.current_head()
    changed = "ci/fixture.py" if case == "protected" else "outside-pr.txt"
    changes = {changed: 201}
    diff = b"fixture diff\n"
    calls = []
    work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Make the fixture clearer.")
    if mode == "ASK":
        # A second chat can run without replacing the checked commit and approval card.
        work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Update the other example too.")
    if case == "check":
        agent.conn.execute("UPDATE source_agent SET check_command = 'exit 1', check_network = 1 WHERE source_id = ?",
                           (agent.sid,))

    def commit(tree, action_id, summary, urls):
        assert summary == "Address the pull request" and urls == [PR_URL]
        calls.append(("commit", action_id))
        return f"{action_id:040x}"

    def push(tree, conn, gh, action_id, start, end, *, authorize, approval_id):
        assert authorize()["mode"] == mode
        assert tree.item["chat_action_id"] == action_id and start == original
        assert bool(approval_id) == (mode == "ASK")
        calls.append(("push", action_id))
        agent.sha = end

    for name, method in {
        "prepare": lambda self: None,
        "pr_diff": lambda self: "PR diff",
        "changed_paths": lambda self: {changed},
        "markers": lambda self, paths: [],
        "staged_paths": lambda self: set(),
        "merge_parent": lambda self, end=None: None,
        "first_parent": lambda self, end: original,
        "stage": lambda self: None,
        "conflicts": lambda self: set(),
        "diff": lambda self, end=None: (changes, diff),
        "credential_diff": lambda self, end=None, paths=None: (
            b"diff --git a/item.txt b/item.txt\n+++ b/item.txt\n@@ -0,0 +1 @@\n+" + b"sk-" + b"y" * 32
            if case == "credential" else b""
        ),
        "unmodified_merge_paths": lambda self, entries: set(),
        "head": lambda self: original,
        "commit": commit,
        "push": push,
    }.items():
        monkeypatch.setattr(WorkTree, name, method)
    if case == "check":
        monkeypatch.setattr(checks, "check", lambda tree, item: (False, b"Fixture check exited with 1.\n", ""))

    def model(task, inputs, **kwargs):
        assert inputs["diff"] == "PR diff"
        return cli.CliResult(dict(report().data, reply="I clarified the example."))

    agent.tick(model)
    if mode == "ASK":
        agent.tick(model)
    action = agent.action()
    assert action["kind"] == "CHAT" and action["result"] == expected
    message = list(work.chat_messages(agent.conn, agent.item_id))[-1]
    if case == "protected":
        assert "Changed protected paths" in message["body"]
        assert agent.escalation()["rule"] == "R-W6 case 2" and not calls
    elif case == "credential":
        assert "looks like a credential in item.txt:1" in message["body"]
        assert agent.escalation()["rule"] == "Credential scan" and not calls
    elif case == "check":
        assert "The source check command failed" in message["body"]
        assert not work._open_escalations(agent.conn, agent.item_id) and not calls
    elif mode == "ASK":
        assert "waiting for approval on the card above" in message["body"]
        cards = work._open_escalations(agent.conn, agent.item_id)
        assert [card["kind"] for card in cards] == ["APPROVE_PUSH", "APPROVE_PUSH"]
        assert calls == [("commit", card["action_id"]) for card in cards]
        agent.answer("Push")
        agent.tick(model_that_must_not_run)
        assert calls[-1] == ("push", action["id"])
        message = list(work.chat_messages(agent.conn, agent.item_id))[-1]
        assert message["pushed_sha"] == agent.current_head() and message["body"] == "I clarified the example."
    else:
        assert calls == [("commit", action["id"]), ("push", action["id"])]
        assert message["pushed_sha"] == agent.current_head() and message["body"] == "I clarified the example."
    assert agent.writes == []


def test_chat_model_error_is_a_failed_answer(agent, unchanged_pr_tree):
    work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Explain the change.")
    agent.tick(lambda *args, **kwargs: cli.CliResult(None, error="The example model timed out."))
    assert agent.action()["result"] == "FAILED"
    assert list(work.chat_messages(agent.conn, agent.item_id))[-1]["body"] == "The example model timed out."
    assert not work._open_escalations(agent.conn, agent.item_id) and agent.writes == []


@pytest.mark.parametrize(("retry_post", "line"), ((False, True), (True, True), (False, False)))
def test_doubt_without_diff_handles_input_and_picks_up_owner_reply(agent, unchanged_pr_tree, retry_post, line):
    agent.mode("ASK")
    event_id = agent.review() if line else agent.comment("fixture-reviewer", "Use a clearer value.", comment_id=51)
    route = f"{API}/pulls/12/comments/51/replies" if line else f"{API}/issues/12/comments"
    if retry_post:
        agent.write_status[route] = 500
        # Let the next tick perform the reply retry.
        hand.set_setting(agent.conn, "agent_actions_per_tick", "1")

    def model(task, inputs, **kwargs):
        return report(outcome="NO_CHANGE", inputs=[
            {"event": inputs["events"][0]["event"], "how": "UNSURE", "reply": "the label"},
        ])

    agent.tick(model)
    action = agent.action()
    assert (action["result"], action["summary"], action["pushed_sha"]) == ("NO_CHANGE", "Asked on the PR: the label", "")
    assert agent.conn.execute("SELECT handled_by_action_id FROM work_event WHERE id = ?", (event_id,)).fetchone()[0] == action["id"]
    assert not agent.conn.execute("SELECT 1 FROM escalation").fetchone()
    assert agent.posts == [(route, {
        "body": "PMD agent: I wasn't sure about the label. I have not changed anything yet. Reply here if it should be different.",
    })]
    if retry_post:
        assert json.loads(action["reply_urls"]) == []
        agent.write_status.clear()
    agent.tick(model_that_must_not_run, minutes=15)
    assert agent.action()["id"] == action["id"] and agent.action()["result"] == "NO_CHANGE"
    assert json.loads(agent.action()["reply_urls"]) == [f"{PR_URL}#comment-{2 if retry_post else 1}"]

    if line:
        answer_id = agent.review(actor="fixture-owner", body="Use the longer label.", comment_id=52, minutes=20,
                                 in_reply_to_id=51)
    else:
        answer_id = agent.comment("fixture-owner", "Use the longer label.", comment_id=52, minutes=20)

    def follow_up(task, inputs, **kwargs):
        assert [event["event"] for event in inputs["events"]] == [str(answer_id)]
        assert inputs["events"][0]["doubt_questions"][0]["body"] == agent.posts[0][1]["body"]
        assert inputs["events"][0]["owner_answer"] is True
        return report(outcome="NO_CHANGE", inputs=[{"event": str(answer_id), "how": "UNSURE", "doubt": "the requested label"}])

    agent.tick(follow_up, minutes=30)
    assert agent.action()["id"] != action["id"]
    assert json.loads(agent.action()["answers_event_ids"]) == [answer_id]


@pytest.mark.parametrize("kind", ("RESOLVE_CONFLICT", "FIX_CHECKS"))
def test_no_diff_doubt_does_not_retry_same_head(agent, unchanged_pr_tree, monkeypatch, kind):
    conflict = kind == "RESOLVE_CONFLICT"
    if conflict:
        agent.pr.update(mergeable=False, mergeable_state="dirty")
        monkeypatch.setattr(WorkTree, "merge", lambda self: ({"item.txt"}, []))
        monkeypatch.setattr(WorkTree, "merge_entries", lambda self: set())
    agent.observe(checks_state="NONE" if conflict else "FAILING")

    agent.tick(lambda *a, **kw: report(
        outcome="UNSURE", doubts=[{"about": "the label", "options": ["Brief", "Clear"], "recommended": 1}],
        conflicts=[{"path": "item.txt", "resolution": "OURS", "why": "Keep the label"}] if conflict else [],
    ))
    action = agent.action()
    assert (action["kind"], action["result"], action["summary"]) == (kind, "NO_CHANGE", "Asked on the PR: the label")
    assert agent.posts == [(f"{API}/issues/12/comments", {
        "body": 'PMD agent: I wasn\'t sure about the label. I have not changed anything yet. My recommendation is "Clear". '
                "Other options: Brief. Reply here if one of the others is right.",
    })]
    assert not agent.conn.execute("SELECT 1 FROM escalation").fetchone()
    agent.tick(model_that_must_not_run, minutes=15)
    assert agent.action()["id"] == action["id"]


def test_ask_prepares_sparse_merge_waits_for_push_and_preserves_answer(agent, tmp_path, monkeypatch):
    agent.local_remote(tmp_path, conflicts=True)
    agent.mode("ASK")
    original = agent.current_head()
    monkeypatch.setenv("GITHUB_TOKEN", WRITE_PLACEHOLDER)
    monkeypatch.setenv("PMD_CONFIG", "fixture-only")
    monkeypatch.setattr(checks.shutil, "which", lambda *args, **kwargs: None)
    command = 'test -z "${GITHUB_TOKEN+x}" && test -z "${PMD_CONFIG+x}" && printf "environment clean\\n"'
    agent.conn.execute("UPDATE source_agent SET check_command = ? WHERE source_id = ?", (command, agent.sid))
    agent.tick(resolving_model)
    action = agent.action()
    folder = agent.config.data_dir / "actions" / str(action["id"])
    assert action["result"] == "PREPARED", action
    assert agent.current_head() == original and agent.posts == []
    assert agent.escalation()["kind"] == "APPROVE_PUSH"
    assert agent.escalation()["prepared"] == str(folder / "diff.patch")
    assert "environment clean" in (folder / "check.log").read_text()
    assert "network not isolated" in (folder / "action.log").read_text()
    saved = agent.answer("Push")
    agent.tick(model_that_must_not_run, minutes=15)
    assert tuple(agent.conn.execute("SELECT * FROM escalation_answer").fetchone()) == saved
    assert agent.action()["result"] == "PUSHED", agent.action()
    assert agent.escalation()["state"] == "ANSWERED"
    assert len(git(agent.remote, "show", "-s", "--format=%P", BRANCH).split()) == 2
    assert f"PMD-Agent: {action['id']}" in git(agent.remote, "log", "-1", "--format=%B", BRANCH)
    assert git(agent.remote, "log", "-1", "--format=%an <%ae>", BRANCH).strip() == "PMD Fixture <fixture@example.invalid>"
    for path, body in INSTRUCTIONS.items():
        assert git(agent.remote, "show", f"{BRANCH}:{path}") == body
    assert [call[0] for call in agent.posts] == [f"{API}/issues/12/comments"]
    assert WRITE_PLACEHOLDER not in repr([tuple(row) for row in agent.conn.execute("SELECT * FROM work_request")])
    assert all(WRITE_PLACEHOLDER not in path.read_text() for path in folder.rglob("*") if path.is_file())


@pytest.fixture
def large_base_merge(agent, tmp_path):
    base_files = {f"base-example-{i}.txt": "base additions\n" * 25 for i in range(11)}
    base_files.update({"CLAUDE.md": "updated base instructions\n", "uv.lock": "updated base lockfile\n",
                       "base-example.bin": b"\0fixture", "base-placeholder.txt": "fixture sk-" + "x" * 32 + "\n",
                       "certs/base-example.pem": "fixture certificate placeholder\n"})
    agent.local_remote(tmp_path, conflicts=True, base_changes={"item.txt": "base\n" + "retained line\n" * 4, **base_files})
    return base_files


@pytest.mark.parametrize("mode", ["AUTO", "ASK"])
def test_merge_checks_count_only_resolved_changes(agent, large_base_merge, mode):
    agent.mode(mode)
    original = agent.current_head()
    base = git(agent.remote, "rev-parse", "main").strip()

    def model(task, inputs, *, cwd, **kwargs):
        result = resolving_model(task, inputs, cwd=cwd, **kwargs)
        (cwd / "item.txt").write_text("base and owner\n" + "retained line\n" * 4)
        return result

    agent.tick(model)
    action = agent.action()
    assert (action["files_changed"], action["lines_changed"]) == (1, 2)
    if mode == "ASK":
        assert action["result"] == "PREPARED", action
        assert agent.current_head() == original
        assert agent.escalation()["kind"] == "APPROVE_PUSH"
        agent.answer("Push")
        agent.tick(model_that_must_not_run, minutes=15)
        assert agent.escalation()["state"] == "ANSWERED"
    assert agent.action()["result"] == "PUSHED", agent.action()
    assert git(agent.remote, "show", "-s", "--format=%P", BRANCH).split() == [original, base]
    for path, body in large_base_merge.items():
        expected = body.decode() if isinstance(body, bytes) else body
        assert git(agent.remote, "show", f"{BRANCH}:{path}") == expected
    assert git(agent.remote, "show", f"{BRANCH}:item.txt") == "base and owner\n" + "retained line\n" * 4
    patch = agent.config.data_dir / "actions" / str(action["id"]) / "diff.patch"
    assert patch.read_text() == git(agent.remote, "diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames",
                                    original, BRANCH, "--")


@pytest.mark.parametrize(("case", "rule", "question"), [
    ("protected", "R-W6 case 2", "Changed protected paths: CLAUDE.md"),
    ("large", "R-W6 case 3", "The diff exceeds 10 files or 200 changed lines."),
    ("credential", "Credential scan", "The change contains something that looks like a credential in item.txt:1. Nothing was committed."),
], ids=["protected", "large", "credential"])
def test_merge_checks_still_guard_agent_edits(agent, large_base_merge, case, rule, question):
    original = agent.current_head()

    def model(task, inputs, *, cwd, **kwargs):
        result = resolving_model(task, inputs, cwd=cwd, **kwargs)
        if case == "protected":
            (cwd / "CLAUDE.md").write_text("instructions edited by the model\n")
        elif case == "large":
            (cwd / "item.txt").write_text("resolution line\n" * 201)
        else:
            (cwd / "item.txt").write_text("fixture sk-" + "y" * 32 + "\n")
        return result

    agent.tick(model)
    action = agent.action()
    assert action["result"] == "ESCALATED", action
    assert agent.escalation()["rule"] == rule
    assert agent.escalation()["question"] == question
    assert agent.current_head() == original and not agent.posts
    if case == "large":
        assert (action["files_changed"], action["lines_changed"]) == (1, 202)
        agent.answer("Go ahead")
        agent.tick(model_that_must_not_run, minutes=15)
        assert agent.action()["result"] == "PUSHED", agent.action()
        assert agent.escalation()["state"] == "ANSWERED"


def test_prepared_merge_requires_original_pr_head_as_first_parent(agent, large_base_merge):
    agent.mode("ASK")
    agent.tick(resolving_model)
    action = agent.action()
    assert action["result"] == "PREPARED", action
    item = work.agent_item(agent.conn, agent.item_id)
    tree = agent.tree(agent.config, item)
    prepared = action["prepared_sha"]
    swapped = git(tree.path, "commit-tree", f"{prepared}^{{tree}}", "-p", f"{prepared}^2", "-p", f"{prepared}^1",
                  "-m", "Fixture merge with parents swapped").strip()
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    with pytest.raises(BranchRefused, match="no longer matches the checked, unprotected diff"):
        tick.deliver(item, dict(action, prepared_sha=swapped), tree, approved=agent.escalation())
    assert agent.current_head() == item["head_sha"] and not agent.posts


@pytest.mark.parametrize("protection", ["default", "protected"])
def test_does_not_push_to_default_or_protected_branch(remote_agent, protection):
    agent = remote_agent
    agent.review()
    if protection == "default":
        agent.default_branch = BRANCH
    else:
        agent.protected = True
    original = agent.current_head()
    agent.tick(editing_model)
    assert agent.action()["result"] == "ESCALATED"
    assert agent.escalation()["kind"] == "RULE"
    assert agent.current_head() == original and agent.posts == []
    assert not agent.conn.execute("SELECT 1 FROM work_request WHERE method = 'PUSH'").fetchone()


def test_push_command_has_one_ref_and_never_receives_token(remote_agent, monkeypatch):
    agent = remote_agent
    agent.review()
    calls = []
    original = subprocess.run

    def record(args, *positional, **options):
        if args[0] == "git":
            calls.append(args)
        return original(args, *positional, **options)

    monkeypatch.setattr(subprocess, "run", record)
    agent.tick(editing_model)
    assert agent.action()["result"] == "PUSHED", agent.action()
    pushes = [args[args.index("push"):] for args in calls if "push" in args]
    assert pushes == [["push", "origin", f"HEAD:refs/heads/{BRANCH}"]]
    assert WRITE_PLACEHOLDER not in repr(calls)
    assert not any("refs/tags/" in arg or "--force" in arg or "--delete" in arg for call in pushes for arg in call)


def test_remote_moved_abandons_without_post_or_push(remote_agent):
    agent = remote_agent
    agent.review()
    newer = None

    def moved(task, inputs, **kwargs):
        nonlocal newer
        result = editing_model(task, inputs, **kwargs)
        commit(agent.topic, {"item.txt": "New owner commit\n"})
        git(agent.topic, "push", str(agent.remote), f"HEAD:refs/heads/{BRANCH}")
        newer = agent.current_head()
        return result

    agent.tick(moved)
    assert agent.action()["result"] == "ABANDONED", agent.action()
    assert agent.current_head() == newer and agent.posts == []
    assert not agent.conn.execute("SELECT 1 FROM work_request WHERE method = 'PUSH'").fetchone()


@pytest.mark.parametrize("control", ["global", "PAUSED", "OWNER_TAKES"])
def test_control_set_during_model_stops_delivery(remote_agent, control):
    agent = remote_agent
    agent.review()
    original = agent.current_head()

    def pause(task, inputs, **kwargs):
        result = editing_model(task, inputs, **kwargs)
        if control == "global":
            hand.set_setting(agent.conn, "agent_paused", "1")
        else:
            agent.conn.execute("INSERT INTO work_control(source_id, kind, number, control, at) VALUES (?, 'PR', 12, ?, ?)",
                               (agent.sid, control, STAMP))
        return result

    agent.tick(pause)
    assert agent.current_head() == original and agent.posts == []
    assert not agent.conn.execute("SELECT 1 FROM work_request WHERE method IN ('POST', 'PUSH')").fetchone()
    assert "paused" in agent.action()["summary"]


def legacy_input_card(agent, event_ids):
    return agent.conn.execute("""
        INSERT INTO escalation(work_item_id, kind, rule, question, context, options, recommended, created_at)
        VALUES (?, 'RULE', 'R-W6 case 4', 'Should I apply this input?', ?, ?, 0, ?)
    """, (agent.item_id, json.dumps({"event_ids": event_ids}), json.dumps(["Ignore this input"]), STAMP)).lastrowid


@pytest.mark.parametrize("prior_card", [False, True])
def test_input_from_any_commenter_triggers_apply_input(agent, monkeypatch, prior_card):
    event_id = agent.review(actor="@Fixture-Stranger")
    agent.comments.append(dict(agent.comments[0], id=52, user={"login": "fixture-owner"},
                               html_url=PR_URL + "#discussion_r52"))
    agent.observe()
    if prior_card:
        legacy_input_card(agent, [event_id])
        agent.conn.execute("UPDATE work_event SET trusted = 0 WHERE id = ?", (event_id,))
        agent.observe()
        assert agent.escalation()["state"] == "STALE"
    item = work.agent_item(agent.conn, agent.item_id)
    assert next(event for event in work.agent_events(agent.conn, item) if event["id"] == event_id)["trusted"]

    monkeypatch.setattr(WorkTree, "prepare", lambda self: None)
    monkeypatch.setattr(WorkTree, "pr_files", lambda self: {"item.txt"})
    monkeypatch.setattr(WorkTree, "pr_diff", lambda self: "")

    def model(task, inputs, **kwargs):
        assert [(event["event"], event["body"]) for event in inputs["events"]] == [(str(event_id), "Use a clearer value")]
        return report(outcome="UNSURE")

    agent.tick(model, minutes=15)
    assert agent.action()["kind"] == "APPLY_INPUT"
    assert agent.action()["model_asked"] == 1
    assert not agent.conn.execute("SELECT 1 FROM escalation WHERE rule = 'R-W6 case 4' AND state = 'OPEN'").fetchone()


def test_answered_legacy_input_card_still_applies_answer(agent):
    event_id = agent.review(actor="fixture-stranger")
    legacy_input_card(agent, [event_id])
    agent.answer("Ignore this input")
    agent.observe()
    assert agent.escalation()["state"] == "OPEN"
    agent.tick(model_that_must_not_run, minutes=15)
    assert agent.escalation()["state"] == "ANSWERED"


def test_trust_is_independent_of_source_settings(agent):
    other_source = hand.add_source(agent.conn, agent.pid, "https://github.com/invented-agent/another", key="another")
    hand.save_source_agent(agent.conn, agent.sid, {"mode": "AUTO", "confirm": "1", "input_from": "ANYONE"})
    for source_id in (agent.sid, other_source):
        trusted = work.trusted_logins(agent.conn, agent.pid, source_id)
        assert "fixture-stranger" in trusted and "" not in trusted


def test_legacy_input_card_stays_open_when_an_event_is_missing(agent):
    event_id = agent.review(actor="fixture-stranger")
    legacy_input_card(agent, [event_id, 999])
    agent.observe()
    assert agent.escalation()["state"] == "OPEN"


def test_off_or_missing_credentials_do_not_act(agent):
    agent.review()
    agent.mode("OFF")
    agent.tick(model_that_must_not_run)
    agent.mode("AUTO")
    (agent.config.data_dir / "secrets" / "github-write-token").unlink()
    agent.tick(model_that_must_not_run)
    assert not agent.conn.execute("SELECT 1 FROM agent_action").fetchone()


def test_reported_usage_limit_is_an_escalation(remote_agent):
    agent = remote_agent
    agent.review()
    agent.tick(lambda *a, **k: cli.CliResult(None, limited=True, error="Claude usage limit reached"))
    assert agent.escalation()["kind"] == "LIMIT"
    assert agent.posts == []


def test_budget_from_recorded_cost_prevents_model(agent):
    hand.set_setting(agent.conn, "agent_provider", "claude")
    agent.review()
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action = tick.action(work.agent_item(agent.conn, agent.item_id), "APPLY_INPUT")
    agent.conn.execute("UPDATE agent_action SET result = 'FAILED', model_cost = 10 WHERE id = ?", (action,))
    agent.tick(model_that_must_not_run)
    assert agent.escalation()["kind"] == "LIMIT"


def test_failing_checks_get_two_daily_attempts(remote_agent):
    agent = remote_agent
    agent.observe(checks_state="FAILING")
    agent.conn.execute("UPDATE source_agent SET check_command = 'exit 1', check_network = 1")
    calls = []

    def model(task, inputs, **kwargs):
        calls.append(inputs)
        return editing_model(task, inputs, **kwargs)

    agent.tick(model)
    agent.tick(model, minutes=15)
    agent.tick(model_that_must_not_run, minutes=30)
    assert len(calls) == 4
    assert [item["checks"][0]["name"] for item in calls] == ["fixture-check"] * 4
    assert calls[1]["retry"].startswith("The source check command failed.")
    assert agent.escalation()["kind"] == "CHECKS"
    assert [r[0] for r in agent.conn.execute("SELECT result FROM agent_action")] == ["FAILED", "FAILED"]
    assert agent.posts == []


def test_failures_before_model_call_do_not_count(review_attempt_agent, monkeypatch):
    agent = review_attempt_agent
    item = work.agent_item(agent.conn, agent.item_id)

    def expired_deadline(self):
        raise GitError("The work action timed out.")

    with monkeypatch.context() as patch:
        patch.setattr(WorkTree, "seconds_left", expired_deadline)
        for minutes in (0, 15):
            agent.tick(model_that_must_not_run, minutes=minutes)
            action = agent.action()
            assert action["result"] == "FAILED"
            assert action["summary"] == "The work action timed out."
            assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 0

    def interrupted_model(*args, **kwargs):
        assert agent.action()["model_asked"] == 1
        raise GitError("The example model call was interrupted.")

    agent.tick(interrupted_model, minutes=30)
    assert agent.action()["summary"] == "The example model call was interrupted."
    assert agent.action()["model_seconds"] == 0
    assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 1


@pytest.mark.parametrize("prior_tries", (0, 1))
def test_answered_unsure_stops_counting_and_answer_call_counts(review_attempt_agent, prior_tries):
    agent = review_attempt_agent
    item = work.agent_item(agent.conn, agent.item_id)
    kind = "APPLY_INPUT"
    calls = []

    def retryable_failure(task, inputs, **kwargs):
        calls.append(inputs.get("owner_answer"))
        return cli.CliResult(None, error="An example failure.")

    if prior_tries:
        agent.tick(retryable_failure)
    agent.tick(lambda *a, **kw: cli.CliResult({"unexpected": True}), minutes=15)
    assert agent.escalation()["kind"] == "UNSURE"
    assert queue.attempts(agent.conn, item, kind, NOW) == prior_tries + 1

    answer = "Keep the example value."
    agent.answer("Do it this way: …", answer)
    assert queue.attempts(agent.conn, item, kind, NOW) == prior_tries + 1
    agent.tick(retryable_failure, minutes=30)
    assert calls == [None] * prior_tries + [answer]
    assert agent.escalation()["state"] == "ANSWERED"
    assert queue.attempts(agent.conn, item, kind, NOW) == prior_tries + 1

    if prior_tries == 0:
        agent.tick(retryable_failure, minutes=45)
        assert calls == [answer, None]
    else:
        agent.tick(model_that_must_not_run, minutes=45)
        assert agent.escalation()["rule"] == "R-W8"
    assert queue.attempts(agent.conn, item, kind, NOW) == 2


def test_dropped_answer_counts_until_the_agent_runs_an_answer(agent):
    item = work.agent_item(agent.conn, agent.item_id)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action = tick.action(item, "APPLY_INPUT")
    agent.conn.execute("UPDATE agent_action SET result = 'ESCALATED', model_asked = 1 WHERE id = ?", (action,))
    escalation = agent.conn.execute("""
        INSERT INTO escalation (work_item_id, action_id, kind, question, recommended, state, created_at)
        VALUES (?, ?, 'APPROVE_PUSH', 'Push the example change?', 0, 'ANSWERED', ?) RETURNING id
    """, (item["id"], action, work.stamp(NOW))).fetchone()[0]
    agent.conn.execute("INSERT INTO escalation_answer (escalation_id, choice, at) VALUES (?, 'Drop it', ?)",
                       (escalation, work.stamp(NOW)))
    assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 1
    tick.action(item, "APPLY_INPUT", answer={"id": escalation})
    assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 0


@pytest.mark.parametrize("at_budget_limit", (False, True))
def test_owner_answer_bypasses_attempt_limit_and_keeps_budget_check(review_attempt_agent, at_budget_limit):
    agent = review_attempt_agent
    item = work.agent_item(agent.conn, agent.item_id)
    calls = []

    def model(task, inputs, **kwargs):
        calls.append(inputs.get("owner_answer"))
        return cli.CliResult(None, cost=0.1, error="An example failure.")

    agent.tick(model)
    agent.tick(model, minutes=15)
    agent.tick(model_that_must_not_run, minutes=30)
    assert agent.escalation()["rule"] == "R-W8"
    assert agent.action()["check_result"] == "NOT_STARTED"
    assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 2

    answer = "Keep the example value."
    agent.answer("Do it this way: …", answer)
    if at_budget_limit:
        hand.set_setting(agent.conn, "agent_provider", "claude")
        hand.set_setting(agent.conn, "agent_daily_budget_usd", "0.20")
        agent.tick(model_that_must_not_run, minutes=45)
        assert agent.escalation()["rule"] == "R-W6 case 9"
        assert calls == [None, None]
    else:
        agent.tick(model, minutes=45)
        assert calls == [None, None, answer]
        assert agent.escalation()["state"] == "ANSWERED"
        assert queue.attempts(agent.conn, item, "APPLY_INPUT", NOW) == 3


def test_question_sends_only_after_answer(remote_agent):
    agent = remote_agent
    event_id = agent.review(body="Why this value?")

    def model(*args, **kwargs):
        return report(outcome="NO_CHANGE", inputs=[{"event": str(event_id), "how": "QUESTION", "draft_answer": "For readability."}])

    original = agent.current_head()
    agent.mode("ASK")
    agent.tick(model)
    assert agent.escalation()["kind"] == "QUESTION" and agent.posts == []
    saved = agent.answer("Send the drafted answer")
    agent.tick(model_that_must_not_run, minutes=15)
    assert agent.escalation()["state"] == "ANSWERED"
    assert tuple(agent.conn.execute("SELECT * FROM escalation_answer").fetchone()) == saved
    assert agent.posts == [(f"{API}/pulls/12/comments/51/replies", {"body": "PMD agent: For readability."})]
    assert agent.current_head() == original


def test_protected_path_rules_and_diff_limits_are_pure():
    for path in (".github/workflows/ci.yaml", "docs/AGENTS.md", "doc/.kiro/rules.md",
                 "db/migrations/version.sql", "project/uv.lock", "project/.env.test", "ci/run", "dir/npm-shrinkwrap.json"):
        assert decide.protected_path(path)
    assert decide.protected_path("api/internal/models.py", ["api/**/models.py"])
    assert not decide.protected_path("src/app.py")
    assert decide.diff_rule({"src/app.py": 2}, {"src/app.py"}, max_files=1, max_lines=2) == ""
    assert decide.diff_rule({"src/other.py": 2}, {"src/app.py"}, max_files=1, max_lines=2)
    assert decide.diff_rule({"src/app.py": None}, {"src/app.py"}, max_files=1, max_lines=2)


def test_editor_invokes_restricted_claude_with_only_file_tools(agent, tmp_path, monkeypatch):
    command = []
    monkeypatch.setattr(cli.shutil, "which", lambda _: "claude")

    def run(args, **kwargs):
        command.extend(args)
        assert kwargs["cwd"] == tmp_path
        assert kwargs["timeout"] == 17
        assert "GITHUB_TOKEN" not in kwargs["env"]
        reply = report().data
        kwargs["on_line"](json.dumps(dict(type="result", subtype="success", structured_output=reply)))
        return subprocess.CompletedProcess(args, 0, stderr="")

    monkeypatch.setenv("GITHUB_TOKEN", WRITE_PLACEHOLDER)
    monkeypatch.setattr(cli.stream, "run", run)
    result = editor.call("Edit the fixture", {"text": "fixture"}, config=agent.config,
                         cwd=tmp_path, timeout=17, budget_usd=1.25, provider="claude", model_name=None, effort=None)
    assert editor.parse(result.data)
    assert json.loads((tmp_path / ".pmd-input" / "action.json").read_text()) == {"text": "fixture"}
    assert command[command.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write"
    assert command[command.index("--max-budget-usd") + 1] == "1.25"
    assert {"--restricted", "--no-session-persistence", "--strict-mcp-config", "--json-schema"} <= set(command)
    assert WRITE_PLACEHOLDER not in repr(command)


def test_doctor_reports_agent_configuration(agent, monkeypatch):
    import shutil

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None)
    results = doctor_checks(replace(agent.config, git_name=""))
    assert (False, "git_name and git_email are required for the work agent") in results
    assert (True, "systemd-run available") in results
    path = agent.config.data_dir / "secrets" / "github-write-token"
    path.chmod(0o644)
    assert (False, "GitHub write token must be a file with mode 600") in doctor_checks(agent.config)


@pytest.mark.parametrize(("case", "expected"), [
    ("clean", "PREPARED"), ("markers", "UNSURE"), ("protected", "RULE"), ("size", "RULE"),
    ("outcome", "PREPARED"), ("unsure-input", "PREPARED"), ("protected-doubt", "RULE"),
    ("form", "UNSURE"), ("reserved", "FAILED"), ("paused", "FAILED"),
    ("credential-codex", "RULE"), ("credential-claude", "RULE"),
])
def test_validation_gates_before_commit(agent, tmp_path, case, expected):
    """Exercise WK-5 independently of subprocesses and remote-ref handling."""
    event_id = agent.review()
    agent.mode("ASK")
    if case.startswith("credential-"):
        hand.set_setting(agent.conn, "agent_provider", case.split("-")[1])
    item = work.agent_item(agent.conn, agent.item_id)
    events = [event for event in work.agent_events(agent.conn, item) if event["id"] == event_id]
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory, transport=httpx.MockTransport(agent.handle_post))
    action_id = tick.action(item, "APPLY_INPUT", events)
    tick.start_artifacts(action_id)
    calls = []

    class Candidate:
        path = tmp_path

        def merge_parent(self, end=None):
            return None

        def changed_paths(self):
            return {"uv.lock"} if case in ("protected", "protected-doubt") else {"item.txt"}

        def markers(self, paths):
            return ["item.txt"] if case == "markers" else []

        def staged_paths(self):
            return {".pmd-input/stray"} if case == "reserved" else set()

        def stage(self):
            calls.append("stage")

        def conflicts(self):
            return set()

        def diff(self, end=None):
            return {"item.txt": 2000 if case == "size" else 2}, b"fixture diff\n"

        def credential_diff(self, end=None, paths=None):
            if case.startswith("credential-"):
                return b"diff --git a/item.txt b/item.txt\n--- a/item.txt\n+++ b/item.txt\n@@ -2 +2 @@\n-old\n+" + b"sk-" + b"x" * 32
            return self.diff(end)[1]

        def unmodified_merge_paths(self, entries):
            return set()

        def head(self):
            return item["head_sha"]

        def seconds_left(self):
            return 10

        def commit(self, action_id, summary, urls):
            calls.append("commit")
            return "2" * 40

        def push(self, conn, gh, action_id, start, end, *, authorize, approval_id):
            authorize()
            assert approval_id and agent.posts == []
            calls.append("push")
            agent.sha = end

    tick.tree_factory = lambda *a, **kw: Candidate()
    attempt = loop.Attempt(tick, action_id, item, events, "APPLY_INPUT")
    attempt.allowed = {"item.txt"}
    part = {"event": str(event_id), "how": "APPLIED"}
    if case in ("unsure-input", "protected-doubt"):
        part.update(how="UNSURE", reply="I used the shorter label")
    result = report(outcome="UNSURE" if case == "outcome" else "CHANGED", inputs=[part],
                    doubts=[{"about": "the label", "options": ["Brief", "Clear"], "recommended": 1}]
                    if case == "outcome" else [])
    parsed = editor.parse(result.data if case != "form" else {"unrecognised": True})
    if case == "paused":
        hand.set_setting(agent.conn, "agent_paused", "1")
        with pytest.raises(WriteRefused, match="paused") as exc:
            attempt.validate(parsed, None)
        tick.finish(action_id, "FAILED", str(exc.value))
    elif case == "markers":
        with pytest.raises(loop.RetryCheck, match="markers"):
            attempt.validate(parsed, None)
        attempt.escalate("UNSURE", "Markers remain after retry.")
    else:
        attempt.validate(parsed, None)
    action = agent.action()
    if action["result"] == "ESCALATED":
        assert agent.escalation()["kind"] == expected
        if case == "protected-doubt":
            assert agent.escalation()["rule"] == "R-W6 case 2"
            assert not agent.conn.execute("SELECT 1 FROM work_reply").fetchone()
        if case.startswith("credential-"):
            assert agent.escalation()["question"] == (
                "The change contains something that looks like a credential in item.txt:2. Nothing was committed."
            )
            assert not action["prepared_sha"] and (tick.folder(action_id) / "diff.patch").read_bytes() == b""
    else:
        assert action["result"] == expected
    assert ("commit" in calls) == (expected == "PREPARED")
    assert agent.posts == []
    if case in ("outcome", "unsure-input"):
        card = agent.escalation()
        assert card["kind"] == "APPROVE_PUSH"
        assert agent.conn.execute("SELECT count(*) FROM escalation").fetchone()[0] == 1
        tick._answer_push(item, action, card)
        assert calls[-1] == "push"
        assert (agent.action()["result"], agent.action()["pushed_sha"]) == ("PUSHED", agent.sha)
        if case == "outcome":
            assert agent.posts[1][0] == f"{API}/issues/12/comments"
            assert 'I went with "Clear". Other options: Brief.' in agent.posts[1][1]["body"]
        else:
            assert agent.posts[0][0] == f"{API}/pulls/12/comments/51/replies"
            assert "I'm not sure: I used the shorter label." in agent.posts[0][1]["body"]
        assert f"/commit/{agent.sha}" in agent.posts[1 if case == "outcome" else 0][1]["body"]


@pytest.mark.parametrize("control", ["clear", "protected", "default", "moved", "paused", "ask", "approved"])
def test_push_boundary_command_and_request_log(agent, monkeypatch, control):
    """Test command construction with a recorded commit and a simulated Git process."""
    item = work.agent_item(agent.conn, agent.item_id)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action = tick.action(item, "RESOLVE_CONFLICT")
    prepared = "2" * 40
    agent.conn.execute("UPDATE agent_action SET check_result = 'PASSED', prepared_sha = ? WHERE id = ?",
                       (prepared, action))
    tree = WorkTree(agent.config, item)
    calls = []

    def git_process(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        outputs = {
            "check-ref-format": b"",
            "remote": (tree.remote + "\n").encode(),
            "ls-remote": f"{item['head_sha']}\trefs/heads/{BRANCH}\n".encode(),
            "rev-parse": f"{prepared}\n".encode(),
            "merge-base": b"",
            "push": b"",
        }
        command = next(arg for arg in argv if arg in outputs)
        return subprocess.CompletedProcess(argv, 0, outputs[command], b"")

    monkeypatch.setattr(subprocess, "run", git_process)
    monkeypatch.setattr(tree, "_linked_git_dir", lambda: tree.clone / ".git" / "worktrees" / "pr-12")
    agent.protected = control == "protected"
    if control == "default":
        agent.default_branch = BRANCH
    if control == "moved":
        agent.sha = "3" * 40
    approval_id = None
    if control in ("ask", "approved"):
        agent.mode("ASK")
    if control == "approved":
        tick.escalate(item, action, "APPROVE_PUSH", "Push the checked commit?")
        agent.answer("Push")
        approval_id = agent.escalation()["id"]

    def authorize():
        if control == "paused":
            hand.set_setting(agent.conn, "agent_paused", "1")

    with tick.read_client(action) as gh:
        if control in ("clear", "approved"):
            tree.push(agent.conn, gh, action, item["head_sha"], prepared, authorize=authorize, approval_id=approval_id)
        else:
            with pytest.raises((BranchRefused, loop.HeadMoved, WriteRefused)):
                tree.push(agent.conn, gh, action, item["head_sha"], prepared, authorize=authorize)
    pushes = [args[args.index("push"):] for args, _ in calls if "push" in args]
    assert pushes == ([["push", "origin", f"HEAD:refs/heads/{BRANCH}"]] if control in ("clear", "approved") else [])
    assert WRITE_PLACEHOLDER not in repr(calls)
    assert agent.conn.execute("SELECT count(*) FROM work_request WHERE method = 'PUSH'").fetchone()[0] == bool(pushes)


def test_check_command_uses_clean_environment_and_reports_network_fallback(tmp_path, monkeypatch):
    tree = SimpleNamespace(path=tmp_path, seconds_left=lambda: 30, deadline=time.monotonic() + 30)
    monkeypatch.setattr(checks.shutil, "which", lambda *args, **kwargs: None)
    monkeypatch.setenv("GITHUB_TOKEN", WRITE_PLACEHOLDER)
    monkeypatch.setenv("PMD_CONFIG", "fixture-only")
    item = {"check_command": 'test -z "${GITHUB_TOKEN+x}" && test -z "${PMD_CONFIG+x}" && echo clean',
            "check_network": 0}
    assert checks.check(tree, item) == (True, b"clean\n", "network not isolated")


@pytest.mark.parametrize(("input_from", "actor"), [("TEAM", "fixture-reviewer"), ("ANYONE", "fixture-stranger")])
def test_answer_is_applied_once_without_changing_the_hand_row(agent, input_from, actor):
    hand.save_source_agent(agent.conn, agent.sid, {"mode": "ASK", "confirm": "1", "input_from": input_from})
    event_id = agent.review(actor=actor)
    item = work.agent_item(agent.conn, agent.item_id)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action_id = tick.action(item, "APPLY_INPUT")
    tick.start_artifacts(action_id)
    tick.finish(action_id, "ESCALATED", "A reviewer asked a question.")
    tick.escalate(item, action_id, "QUESTION", "What should the agent send?",
                  context={"event_id": event_id, "event_ids": [event_id], "draft_answer": "For readability."})
    answer = agent.answer("Send the drafted answer", "For clarity.")
    agent.tick(model_that_must_not_run)
    agent.tick(model_that_must_not_run, minutes=15)
    assert agent.escalation()["state"] == "ANSWERED"
    assert tuple(agent.conn.execute("SELECT * FROM escalation_answer").fetchone()) == answer
    assert agent.posts == [(f"{API}/pulls/12/comments/51/replies", {"body": "PMD agent: For clarity."})]
    assert agent.action()["result"] == "NO_CHANGE"


def test_claude_limit_is_recorded_without_an_edit_fallback(agent, tmp_path):
    event_id = agent.review()
    item = work.agent_item(agent.conn, agent.item_id)
    event = next(e for e in work.agent_events(agent.conn, item) if e["id"] == event_id)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory,
                         tree_factory=lambda *a, **kw: SimpleNamespace(path=tmp_path, seconds_left=lambda: 30),
                         model=lambda *a, **kw: cli.CliResult(None, limited=True, cost=0.1, seconds=0.25))
    action = tick.action(item, "APPLY_INPUT", [event])
    tick.start_artifacts(action)
    attempt = loop.Attempt(tick, action, item, [event], "APPLY_INPUT")
    assert attempt.model({}, 1, 0.2) is None
    assert agent.escalation()["kind"] == "LIMIT"
    assert agent.action()["model_cost"] == 0.1
    assert agent.action()["provider"] == "claude"


def test_exhausted_check_attempts_stop_before_the_model(agent):
    agent.observe(checks_state="FAILING")
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    item = work.agent_item(agent.conn, agent.item_id)
    for _ in range(2):
        action = tick.action(item, "FIX_CHECKS")
        agent.conn.execute("UPDATE agent_action SET result = 'FAILED', model_asked = 1 WHERE id = ?", (action,))
    agent.tick(model_that_must_not_run)
    assert agent.escalation()["kind"] == "CHECKS"
    assert agent.action()["check_result"] == "NOT_STARTED"


@pytest.mark.parametrize("selection", ("codex", "claude"))
def test_queue_and_model_use_provider_for_budget(agent, selection, tmp_path, monkeypatch):
    agent.review()
    hand.save_agent_model(agent.conn, {
        "agent_provider": selection, "agent_model": f"{selection}-example", "agent_effort": "high",
    })
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    item = work.agent_item(agent.conn, agent.item_id)
    previous = tick.action(item, "FIX_CHECKS")
    agent.conn.execute("UPDATE agent_action SET result = 'FAILED', model_cost = 10 WHERE id = ?", (previous,))

    class Candidate:
        path = tmp_path

        def prepare(self):
            pass

        def pr_files(self):
            return {"item.txt"}

        def pr_diff(self):
            return ""

        def seconds_left(self):
            return 20

    def model(*args, **kwargs):
        assert selection == "codex" and kwargs["model_name"] == "codex-example"
        running = work.agent_queue(agent.conn, NOW)["working"]
        assert running[0]["step"] == "Asking codex-example (attempt 1 of 2)"
        return cli.CliResult(None, provider="codex", limited=True, error="Codex usage limit reached")

    tick.tree_factory = lambda *args, **kwargs: Candidate()
    monkeypatch.setattr(editor, "call", model)
    before = work.agent_queue(agent.conn, NOW)
    if selection == "codex":
        assert before["queued"][0]["kind"] == "APPLY_INPUT"
    else:
        assert before["held"][0]["reason"] == "USD budget left below 1 cent"
    tick.run({(agent.sid, 12): agent.payload()})
    action = agent.action()
    assert action["result"] == "ESCALATED" and action["provider"] == selection
    assert action["model"] == f"{selection}-example" and action["model_cost"] == 0
    escalation = agent.escalation()
    assert escalation["kind"] == "LIMIT"
    assert escalation["question"] == ("Codex reported a usage limit." if selection == "codex"
                                      else "The remaining action budget is below one cent.")


def test_codex_without_isolation_finishes_failed(agent, tmp_path, monkeypatch):
    agent.review()

    class Candidate:
        path = tmp_path

        def prepare(self):
            pass

        def pr_files(self):
            return {"item.txt"}

        def pr_diff(self):
            return ""

        def seconds_left(self):
            return 20

    monkeypatch.setattr(codex_editor.shutil, "which", lambda _: None)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory, tree_factory=lambda *a, **kw: Candidate())
    tick.run({(agent.sid, 12): agent.payload()})
    assert agent.action()["result"] == "FAILED"
    assert agent.action()["summary"] == codex_editor.ISOLATION_ERROR
    assert agent.action()["model"] == "gpt-6.2-sol"


@pytest.mark.parametrize(("case", "reason"), [
    ("paused", "Paused"),
    ("takeover", "You took it over"),
    ("waiting", "Waiting for your answer"),
    ("attempts", "Today's attempt limit reached"),
    ("stacked", "Waiting for a lower stacked PR"),
    ("fork", "From a fork"),
    ("missing_login", "GitHub login missing"),
])
def test_agent_queue_held_reasons(agent, case, reason):
    agent.review(actor="" if case == "missing_login" else "fixture-reviewer")
    conn = agent.conn
    item = work.agent_item(conn, agent.item_id)
    tick = loop.WorkTick(conn, agent.config, None, NOW, agent.factory)
    if case in ("paused", "takeover"):
        hand.control_work(conn, item, "PAUSED" if case == "paused" else "OWNER_TAKES")
    elif case == "waiting":
        action = tick.action(item, "APPLY_INPUT")
        tick.start_artifacts(action)
        tick.finish(action, "ESCALATED", "Example question")
        tick.escalate(item, action, "UNSURE", "Example question")
    elif case == "attempts":
        for _ in range(2):
            action = tick.action(item, "APPLY_INPUT")
            tick.start_artifacts(action)
            tick.finish(action, "FAILED", "Example failure")
            conn.execute("UPDATE agent_action SET model_asked = 1 WHERE id = ?", (action,))
    elif case == "stacked":
        work.upsert_item(conn, dict(item, number=11, merge_state="CONFLICT"))
        conn.execute("""
            INSERT INTO work_link(kind, from_source_id, from_kind, from_number, to_source_id, to_kind,
                                  to_number, seen_at, src_url)
            VALUES ('STACKED_ON', ?, 'PR', 12, ?, 'PR', 11, ?, ?)
        """, (agent.sid, agent.sid, STAMP, PR_URL))
    elif case == "fork":
        agent.pr["head"]["repo"]["full_name"] = "invented-fork/fixture"
        agent.observe()
    row = next(entry for entry in work.agent_queue(conn, NOW)["held"] if entry["item"]["id"] == agent.item_id)
    assert row["reason"] == reason
    if case == "waiting":
        assert row["escalation_href"].endswith(f"#escalation-{agent.escalation()['id']}")


def test_agent_queue_and_tick_share_order_and_observed_gate(agent, monkeypatch):
    agent.review()
    conn = agent.conn
    item = work.agent_item(conn, agent.item_id)
    conflict_id = work.upsert_item(conn, dict(item, number=13, merge_state="CONFLICT"))
    issue_id = work.upsert_item(conn, dict(item, kind="ISSUE", number=14, state="NEW",
                                         details=json.dumps({"active": True, "owner_logins": ["fixture-owner"]})))
    selected = queue.candidates(conn, NOW)
    expected = [(conflict_id, "RESOLVE_CONFLICT"), (agent.item_id, "APPLY_INPUT"), (issue_id, "PLAN_ISSUE")]
    assert [(c.item["id"], c.kind) for c in selected] == expected
    hand.set_setting(conn, "agent_actions_per_tick", "2")
    data = work.agent_queue(conn, NOW)
    assert [(c["item"]["id"], c["kind"]) for c in data["queued"]] == expected
    assert not any(c["service"] for c in data["queued"])

    tick = loop.WorkTick(conn, agent.config, None, NOW, agent.factory)
    acted = []
    monkeypatch.setattr(tick, "act", lambda selected, raw, kind, events: acted.append((selected["id"], kind)))
    tick.run({(agent.sid, 12): agent.payload(), (agent.sid, 13): agent.payload()})
    assert acted == expected[:2]
    raw_issue = {"state": "open", "assignees": [{"login": "fixture-owner"}]}
    monkeypatch.setattr(issue, "act", lambda tick, item, raw, kind, approval: acted.append((item["id"], kind)))
    issue.run(tick, {(agent.sid, 14): raw_issue})
    assert acted == expected[:2]
    tick = loop.WorkTick(conn, agent.config, None, NOW, agent.factory)
    monkeypatch.setattr(tick, "act", lambda selected, raw, kind, events: acted.append((selected["id"], kind)))
    tick.run({(agent.sid, 12): agent.payload()})
    issue.run(tick, {(agent.sid, 14): raw_issue})
    assert acted == [*expected[:2], expected[1], expected[2]]


def test_tick_defers_a_pr_when_refresh_makes_no_progress(agent, monkeypatch):
    work.add_chat_message(agent.conn, agent.item_id, "OWNER", "Explain the fixture.")
    item = work.agent_item(agent.conn, agent.item_id)
    other = work.upsert_item(agent.conn, dict(item, number=13, merge_state="CONFLICT"))
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory, cycle=loop.WorkCycle(remaining=1))
    refreshed, acted = [], []

    def before_action(item):
        refreshed.append(item["id"])
        assert len(refreshed) <= 3
        return item["id"] == other

    monkeypatch.setattr(tick, "act", lambda item, payload, kind, events: acted.append((item["id"], kind)))
    tick.run({(agent.sid, 12): agent.payload(), (agent.sid, 13): agent.payload()}, before_action=before_action)
    assert refreshed == [agent.item_id, agent.item_id, other]
    assert acted == [(other, "RESOLVE_CONFLICT")]
    assert work.pending_chat(agent.conn, agent.item_id)


def test_tick_returns_busy_when_the_service_holds_the_work_lock(agent, monkeypatch):
    hand.set_setting(agent.conn, "agent_service_seen_at", STAMP)
    lock = loop.exclusive

    def nonblocking_lock(path, what, *, wait=False):
        assert not wait
        return lock(path, what)

    monkeypatch.setattr(loop, "exclusive", nonblocking_lock)
    with lock(agent.config.data_dir / "work.lock", "agent service"):
        result = loop.run_tick(agent.conn, agent.config, None, now=NOW, observed={}, github_factory=agent.factory)
    assert result == "A work tick is in progress."


def test_conflict_tick_returns_after_a_protected_path_escalation(agent, unchanged_pr_tree, monkeypatch):
    agent.pr.update(mergeable=False, mergeable_state="dirty")
    agent.observe()
    checked_paths = {"item.txt", "CLAUDE.md"}
    monkeypatch.setattr(WorkTree, "merge", lambda self: ({"item.txt"}, {}))
    monkeypatch.setattr(WorkTree, "merge_entries", lambda self: set())
    monkeypatch.setattr(WorkTree, "merge_parent", lambda self, end=None: "base")
    monkeypatch.setattr(WorkTree, "changed_paths", lambda self, start=None: checked_paths)
    calls = []

    def model(task, inputs, **kwargs):
        calls.append(inputs["conflicts"])
        return report(conflicts=[{"path": "item.txt", "resolution": "BOTH", "why": "Keep both changes"}])

    agent.tick(model)
    assert calls == [["item.txt"]]
    assert agent.action()["result"] == "ESCALATED"
    assert agent.escalation()["rule"] == "R-W6 case 2"
    assert agent.escalation()["question"] == "Changed protected paths: CLAUDE.md"
    agent.tick(model_that_must_not_run)
    assert agent.conn.execute("SELECT count(*) FROM agent_action").fetchone()[0] == 1


def test_agent_queue_page_detail_and_live_activity(agent, client):
    agent.review()
    conn = agent.conn
    item = work.agent_item(conn, agent.item_id)
    work.upsert_item(conn, dict(item, kind="ISSUE", number=41, state="NEW",
                               details=json.dumps({"active": True, "owner_logins": ["fixture-owner"]})))
    page = client.get("/work/agent").text
    assert "Up next" in page and "fixture#12" in page and "Waiting for service" in page
    assert "Plan issue" in page and 'data-agent-count aria-label="2 agent actions"' in page
    assert "Agent queue · #1 · waiting for service" in client.get("/work/pulls/fixture/12").text
    assert "Agent queue · #2 · waiting for service" in client.get("/work/issues/fixture/41").text
    hand.control_work(conn, item, "PAUSED")
    assert "Paused</a>" in client.get("/work/pulls/fixture/12").text

    tick = loop.WorkTick(conn, agent.config, None, NOW, agent.factory)
    action = tick.action(item, "APPLY_INPUT")
    tick.start_artifacts(action)
    tick.step(action, "Running checks")
    result = client.get(f"/activity.json?agent_page=1&item_id={item['id']}")
    entry = next(run for run in result.json()["running"] if run["kind"] == "agent")
    assert result.headers["Cache-Control"] == "no-store"
    assert entry["step"] == "Agent · fixture#12 · Running checks" and entry["href"] == "/work/agent"
    assert entry["model"] == "gpt-6.2-sol"
    assert "Running checks" in result.json()["agent_html"] and "Running checks" in result.json()["agent_item_html"]
    tick.finish(action, "NO_CHANGE", "Example completed")
    recent = client.get("/work/agent").text
    assert "Example completed" in recent and f"/work/actions/{action}/log" in recent
    assert "NO_CHANGE Example completed" in client.get(f"/work/actions/{action}/log").text

    (agent.config.data_dir / "secrets" / "github-write-token").unlink()
    assert "The write token is missing." in client.get("/work/agent").text
    agent.mode("OFF")
    assert work.agent_queue(conn, NOW)["off"][0]["count"] == 2
    assert "The agent is OFF for every repository." in client.get("/work/agent").text


class ServiceGitHub:
    def __init__(self, agent):
        self.agent = agent
        self.now = NOW + timedelta(days=4, hours=13)  # Saturday, 22:00 UTC
        self.tip = "fixture-base"
        self.other_pulls = []
        self.issues = []
        self.login = "Fixture-Owner"
        self.calls = []
        self.delays = []
        self.limit = None
        (agent.config.data_dir / "secrets" / "github-token").write_text("example-read-placeholder")

    def handle(self, request):
        path = unquote(request.url.path)
        pr = self.agent.payload()["pr"]
        pulls = [pr, *self.other_pulls]
        by_number = {str(pull["number"]): pull for pull in pulls}
        if path == "/user":
            value = {"login": self.login}
        elif path == f"{API}/pulls":
            assert {key: request.url.params[key] for key in ("state", "sort", "direction")} == {
                "state": "open", "sort": "updated", "direction": "desc"}
            if self.limit is not None:
                headers = {"x-ratelimit-remaining": "0", **self.limit}
                return httpx.Response(403, headers=headers)
            value = [{key: pull[key] for key in ("number", "state", "user", "head", "base", "updated_at", "requested_reviewers") if key in pull}
                     for pull in pulls if pull["state"] == "open"]
        elif path == f"{API}/issues":
            assert request.url.params["state"] == "open" and request.url.params["assignee"] == self.login.lower()
            value = [raw for raw in self.issues if raw["state"] == "open"
                     and {"login": self.login.lower()} in raw["assignees"]]
        elif path.startswith(f"{API}/issues/") and path.rsplit("/", 1)[-1].isdecimal():
            value = next(raw for raw in self.issues if str(raw["number"]) == path.rsplit("/", 1)[-1])
        elif path == f"{API}/branches/main":
            value = {"commit": {"sha": self.tip}}
        elif path.startswith(f"{API}/pulls/") and path.rsplit("/", 1)[-1] in by_number:
            value = by_number[path.rsplit("/", 1)[-1]]
        elif path == f"{API}/pulls/12/comments":
            value = self.agent.comments
        elif path == f"{API}/pulls/12/reviews":
            value = self.agent.reviews
        elif path.endswith(("/reviews", "/timeline", "/comments", "/sub_issues")):
            value = []
        elif path.endswith("/check-runs"):
            value = {"check_runs": [], "total_count": 0}
        else:
            return self.agent.handle_read(request)
        etag = str(hash(json.dumps(value, sort_keys=True)))
        status = 304 if request.headers.get("if-none-match") == etag else 200
        self.calls.append((path, status))
        return httpx.Response(status, headers={"etag": etag}, json=value if status == 200 else None)

    def run(self, *, once=False, model=model_that_must_not_run, on_wait=None):
        def wait(seconds):
            self.delays.append(seconds)
            self.now += timedelta(seconds=seconds)
            if on_wait is not None and len(self.delays) == 1:
                on_wait()
            else:
                signal.raise_signal(signal.SIGTERM)

        def factory(token, log):
            return ReadOnlyGitHub(token, log=log, transport=httpx.MockTransport(self.handle))

        assert run_service(self.agent.config, github_factory=factory, model=model, once=once, sleep=wait,
                           transport=httpx.MockTransport(self.agent.handle_post),
                           clock=lambda: self.now, tree_factory=self.agent.tree) == 0


@pytest.mark.parametrize("withdrawn", [False, True])
def test_service_refreshes_the_approval_when_the_merge_wait_expires(agent, withdrawn):
    github = ServiceGitHub(agent)
    github.now = NOW
    agent.conn.execute("UPDATE source_agent SET merge_approved = 1")
    agent.approval(minutes=-10)
    agent.reviews[0]["submitted_at"] = work.stamp(NOW - timedelta(minutes=10) + timedelta(seconds=5))

    def review_changes():
        if withdrawn:
            agent.reviews[0]["state"] = "DISMISSED"

    github.run(on_wait=review_changes)
    assert [status for path, status in github.calls if path == f"{API}/pulls/12/reviews"][:2] == [
        200, 200 if withdrawn else 304,
    ]
    assert bool(agent.writes) == (not withdrawn)
    if not withdrawn:
        assert agent.action()["result"] == "MERGED"


def test_service_reads_new_review_input_and_acts_on_saturday(agent, monkeypatch):
    github = ServiceGitHub(agent)
    hand.set_setting(agent.conn, "work_hours", "08:00-16:00")
    hand.set_setting(agent.conn, "agent_poll_seconds", "7")
    monkeypatch.setattr(WorkTree, "prepare", lambda self: None)
    monkeypatch.setattr(WorkTree, "pr_files", lambda self: {"item.txt"})
    monkeypatch.setattr(WorkTree, "pr_diff", lambda self: "")
    received = []

    def new_comment():
        at = work.stamp(github.now)
        agent.pr["updated_at"] = at
        agent.comments.append(dict(id=51, user={"login": "fixture-reviewer"}, path="item.txt",
                                   body="Use the updated fixture value", created_at=at))
        assert agent.conn.execute("SELECT count(*) FROM work_event WHERE kind = 'REVIEW_COMMENT'").fetchone()[0] == 0

    def model(task, inputs, **kwargs):
        received.extend(event["body"] for event in inputs["events"])
        assert work.agent_service_age(agent.conn, github.now) == 0
        return report(outcome="UNSURE")

    github.run(model=model, on_wait=new_comment)
    assert github.now.weekday() == 5 and github.now.hour == 22
    assert received == ["Use the updated fixture value"]
    assert agent.action()["kind"] == "APPLY_INPUT"
    assert github.delays == [7, 7]
    assert [status for path, status in github.calls if path == f"{API}/pulls"] == [200, 200, 304]
    assert [status for path, status in github.calls if path == f"{API}/pulls/12"] == [200, 200]


def test_service_skips_unchanged_pr_and_closes_it_once_when_it_disappears(agent):
    github = ServiceGitHub(agent)
    github.run(on_wait=lambda: None)
    assert [status for path, status in github.calls if path == f"{API}/pulls"] == [200, 304]
    assert [status for path, status in github.calls if path == f"{API}/branches/main"] == [200, 304]
    assert github.calls.count((f"{API}/pulls/12", 200)) == 1
    assert (agent.config.data_dir / "github-cache" / "agent" / f"{agent.sid}.json").is_file()
    assert not agent.conn.execute("SELECT 1 FROM agent_action").fetchone()

    github.calls.clear()
    github.delays.clear()
    agent.pr.update(state="closed", merged_at=work.stamp(github.now))
    interrupted = loop.WorkTick(agent.conn, agent.config, None, github.now, agent.factory)
    action_id = interrupted.action(work.agent_item(agent.conn, agent.item_id), "APPLY_INPUT")
    agent.conn.execute("UPDATE agent_action SET prepared_sha = ? WHERE id = ?", (agent.sha, action_id))
    github.run(on_wait=lambda: None)
    assert [status for path, status in github.calls if path == f"{API}/pulls/12"] == [200]
    assert agent.conn.execute("SELECT github_state FROM work_item WHERE id = ?", (agent.item_id,)).fetchone()[0] == "MERGED"
    assert agent.action()["result"] == "PUSHED"


def test_service_resolves_read_token_login_and_retries_failed_rotation(agent, monkeypatch):
    github = ServiceGitHub(agent)
    hand.set_setting(agent.conn, "work_login", "")
    login_calls = []
    original = github.handle

    def handle(request):
        if request.url.path == "/user":
            login_calls.append(request.headers["authorization"])
            if len(login_calls) == 2:
                return httpx.Response(401)
        return original(request)

    monkeypatch.setattr(github, "handle", handle)
    service = AgentService(agent.conn, agent.config, lambda token, log: ReadOnlyGitHub(
        token, log=log, transport=httpx.MockTransport(github.handle)), lambda: github.now, Event())
    try:
        def poll():
            service.cycle(model=model_that_must_not_run, transport=None, tree_factory=agent.tree)
        poll()
        poll()
        assert work.setting(agent.conn, "work_login") == "fixture-owner"
        assert len(login_calls) == 1
        (agent.config.data_dir / "secrets" / "github-token").write_text("rotated-read-placeholder")
        github.login = "Fixture-Next"
        poll()
        assert work.setting(agent.conn, "work_login") == "fixture-owner"
        assert "GitHub refused the token (401)" in work.setting(agent.conn, "agent_service_error")
        poll()
        assert work.setting(agent.conn, "work_login") == "fixture-next"
        assert len(login_calls) == 3 and login_calls[0] != login_calls[1] == login_calls[2]
    finally:
        service.close()


@pytest.mark.parametrize("merged", [False, True])
def test_service_retires_reviews_no_longer_requested(agent, merged):
    github = ServiceGitHub(agent)
    other = dict(agent.pr, number=13, user={"login": "fixture-other"},
                 requested_reviewers=[{"login": "Fixture-Owner"}])
    github.other_pulls = [other]

    def remove_request():
        assert [item["number"] for item in work.reviews_owed(agent.conn)["items"]] == [13]
        if merged:
            other.update(state="closed", merged_at=STAMP)
        else:
            other["requested_reviewers"] = []

    github.run(on_wait=remove_request)
    assert not work.reviews_owed(agent.conn)["items"]
    assert [path for path, _ in github.calls if path.startswith(f"{API}/pulls/13")] == (
        [f"{API}/pulls/13"] if merged else [])


@pytest.mark.parametrize("closed", [False, True])
def test_service_reconciles_missing_assigned_issue(agent, closed):
    github = ServiceGitHub(agent)
    agent.mode("OFF")
    raw = dict(number=41, title="Fixture issue", state="open", user={"login": "fixture-owner"},
               assignees=[{"login": "fixture-owner"}], updated_at=STAMP)
    github.issues = [raw]

    def remove_issue():
        assert [(item["number"], item["turn"]) for item in work.my_issues(agent.conn)["items"]] == [(41, "OWNER")]
        if closed:
            raw["state"] = "closed"
        else:
            raw["assignees"] = []

    github.run(on_wait=remove_issue)
    assert [item["github_state"] for item in work.my_issues(agent.conn)["items"]] == (["CLOSED"] if closed else [])
    assert [path for path, _ in github.calls].count(f"{API}/issues/41") == 1
    assert not agent.conn.execute("SELECT 1 FROM agent_action").fetchone()


def test_service_rechecks_mergeability_after_base_branch_moves(agent, monkeypatch):
    github = ServiceGitHub(agent)
    acted = []

    def move_base():
        github.tip = "new-fixture-base"
        agent.pr.update(mergeable=False, mergeable_state="dirty")

    def act(tick, item, payload, kind, events):
        acted.append((kind, payload["pr"]["mergeable"]))
        signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(loop.WorkTick, "act", act)
    github.run(on_wait=move_base)
    assert acted == [("RESOLVE_CONFLICT", False)]
    assert github.calls.count((f"{API}/pulls/12", 200)) == 2


def test_service_selects_one_action_in_queue_order_and_skips_other_authors(agent, monkeypatch):
    github = ServiceGitHub(agent)
    agent.pr.update(mergeable=False, mergeable_state="dirty")
    github.other_pulls = [dict(agent.pr, number=13), dict(agent.pr, number=14, user={"login": "fixture-other"})]
    acted = []
    monkeypatch.setattr(loop.WorkTick, "act", lambda tick, item, payload, kind, events: acted.append((item["number"], kind)))
    github.run(once=True)
    assert acted == [(12, "RESOLVE_CONFLICT")]
    assert (f"{API}/pulls/13", 200) in github.calls
    assert not any(path.startswith(f"{API}/pulls/14") for path, _ in github.calls)
    tick = loop.WorkTick(agent.conn, agent.config, None, NOW, agent.factory)
    action_id = tick.action(work.agent_item(agent.conn, agent.item_id), "APPLY_INPUT")
    agent.mode("OFF")
    github.calls.clear()
    github.run(once=True)
    assert (f"{API}/pulls", 304) in github.calls
    assert acted == [(12, "RESOLVE_CONFLICT")]
    assert tick._action_row(action_id)["result"] is None


def test_service_runs_issue_queue_after_pr_queue_and_keeps_closing_links(agent, monkeypatch):
    github = ServiceGitHub(agent)
    agent.pr.update(mergeable=False, mergeable_state="dirty", body="Closes #41")
    github.issues = [dict(number=number, title=f"Fixture issue {number}", state="open",
                          user={"login": "fixture-reporter"}, assignees=[{"login": "fixture-owner"}],
                          updated_at=STAMP) for number in (41, 42, 43)]
    github.issues[-1]["pull_request"] = {"html_url": f"https://github.com/{REPO}/pull/43"}
    acted = []

    def pr_action(tick, item, payload, kind, events):
        acted.append((item["number"], kind))
        agent.pr.update(mergeable=True, mergeable_state="clean", updated_at=work.stamp(github.now + timedelta(seconds=1)))

    original = github.handle

    def handle(request):
        if request.url.path == f"{API}/issues/42/comments":
            return httpx.Response(200, json=[dict(id=43, user={"login": "fixture-commenter"},
                                                 body="Add a fixture example.", created_at=STAMP)])
        return original(request)

    def issue_action(tick, item, raw, kind, **kwargs):
        assert [entry["body"] for entry in issue.issue_input(tick, item, raw)["comments"]] == ["Add a fixture example."]
        acted.append((item["number"], kind))
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(github, "handle", handle)
    monkeypatch.setattr(loop.WorkTick, "act", pr_action)
    monkeypatch.setattr(issue, "act", issue_action)
    github.run()
    assert acted == [(12, "RESOLVE_CONFLICT"), (42, "PLAN_ISSUE")]
    details = work.work_item_detail(agent.conn, "fixture", "ISSUE", 41)["details"]
    assert details["closing_pr"]["number"] == 12
    assert [status for path, status in github.calls if path == f"{API}/issues"] == [200, 304]
    assert [status for path, status in github.calls if path == f"{API}/issues/41/timeline"] == [200]
    assert not any(path.startswith(f"{API}/issues/43/") for path, _ in github.calls)
    assert agent.conn.execute("SELECT 1 FROM work_link WHERE kind = 'CLOSES' AND gone_at IS NULL").fetchone()


def test_service_rereads_queued_pr_even_when_listing_is_unchanged(agent, monkeypatch):
    github = ServiceGitHub(agent)
    acted = []

    def enable_candidate():
        agent.review()
        agent.pr["title"] = "Updated fixture PR detail"

    def act(tick, item, payload, kind, events):
        acted.append((kind, payload["pr"]["title"]))
        signal.raise_signal(signal.SIGTERM)

    monkeypatch.setattr(loop.WorkTick, "act", act)
    github.run(on_wait=enable_candidate)
    assert acted == [("APPLY_INPUT", "Updated fixture PR detail")]
    assert [status for path, status in github.calls if path == f"{API}/pulls"] == [200, 304]
    assert github.calls.count((f"{API}/pulls/12", 200)) == 2


@pytest.mark.parametrize("reset_delay", (None, 42))
def test_service_waits_for_github_rate_limit_reset(agent, reset_delay):
    github = ServiceGitHub(agent)
    github.limit = {} if reset_delay is None else {"x-ratelimit-reset": str(int(github.now.timestamp()) + reset_delay)}
    github.run()
    assert github.delays == [60 if reset_delay is None else reset_delay]
    assert work.setting(agent.conn, "agent_service_error") == f"{REPO}: GitHub rate limit reached"


def test_service_continues_after_one_source_fails(agent, monkeypatch):
    github = ServiceGitHub(agent)
    failing_repo = "invented-agent/unavailable"
    agent.conn.execute("UPDATE source SET github_repo = ? WHERE id = ?", (failing_repo, agent.sid))
    project = hand.create_project(agent.conn, "OTHER", "Other fixture")
    sid = hand.add_source(agent.conn, project, f"https://github.com/{REPO}", key="other")
    agent.conn.execute("INSERT INTO source_agent(source_id, mode) VALUES (?, 'ASK')", (sid,))
    original = github.handle

    def handle(request):
        if request.url.path == f"/repos/{failing_repo}/pulls":
            return httpx.Response(503)
        return original(request)

    monkeypatch.setattr(github, "handle", handle)
    github.run(once=True)
    assert work.setting(agent.conn, "agent_service_error") == f"{failing_repo}: GitHub answered 503 for /repos/{failing_repo}/pulls"
    assert agent.conn.execute("SELECT github_state FROM work_item WHERE source_id = ? AND number = 12", (sid,)).fetchone()[0] == "OPEN"


def test_agent_service_page_status_and_live_counts(agent, client):
    agent.review()
    conn = agent.conn
    fallback = "Agent service not running"
    assert fallback in client.get("/work/agent").text
    hand.set_setting(conn, "agent_service_seen_at", work.stamp(NOW - timedelta(seconds=4)))
    queued = client.get("/work/agent").text
    assert "Agent service running · checked GitHub" in queued and ">just now</time>" in queued
    assert "within seconds" in queued and "Queued · 1" in queued
    for result, ended in (("PUSHED", STAMP), ("FAILED", STAMP), ("FAILED", work.stamp(NOW - timedelta(days=1))), (None, None)):
        conn.execute("INSERT INTO agent_action(work_item_id, kind, started_at, ended_at, result) VALUES (?, 'APPLY_INPUT', ?, ?, ?)",
                     (agent.item_id, ended or STAMP, ended, result))
    running = client.get("/work/agent").text
    assert "Working · 1" in running and "Queued · 0" in running
    assert "Done today · 1" in running and "Failed today · 1" in running
    pulls = client.get("/work/pulls?f=agent").text
    assert "Agent working" in pulls and "Fixture" in pulls
    hand.set_setting(conn, "agent_service_seen_at", work.stamp(NOW - timedelta(minutes=2)))
    assert fallback in client.get("/work/agent").text
