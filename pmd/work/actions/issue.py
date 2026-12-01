"""Plan and deliver changes to assigned issues after the issues feed."""

import json
import re

from ...adapters.links import item_url
from ...data import work
from ...data.db import transaction
from ...model import editor
from ...sources.git import GitError
from ...sources.github import GitHubError, GitHubNotFound, login, owner_issue, owner_pull
from .. import decide
from ..loop import Attempt, RetryCheck, _cents, _json_file, _merge_status
from ..tree import BranchRefused, HeadMoved
from ..writer import GitHubWriter, PostError, WriteRefused, write_item
from . import plan


def run(tick, observed):
    candidates = []
    for (source_id, number), raw in observed.items():
        row = tick.conn.execute("SELECT id FROM work_item WHERE source_id = ? AND kind = 'ISSUE' AND number = ?",
                                (source_id, number)).fetchone()
        item = work.agent_item(tick.conn, row["id"]) if row else None
        if not item:
            continue
        owners, _ = work.owner_logins(tick.conn, item["project_id"])
        if raw.get("state") != "open" or not owner_issue(raw, owners):
            continue
        details = json.loads(item["details"])
        control = work.agent_control(tick.conn, item)
        if details.get("closing_pr") or control["paused"] or control["owner_takes"]:
            continue
        choice = next_action(tick, item)
        if choice:
            priority, kind, record = choice
            candidates.append((priority, item["id"], kind, item, raw, record))
    for _, _, kind, item, raw, record in sorted(candidates):
        control = work.agent_control(tick.conn, item)
        if control["paused"] or control["owner_takes"]:
            continue
        if not tick.take_slot():
            break
        if kind == "ANSWER":
            answer(tick, item, raw, record)
        elif kind == "DELIVER":
            deliver(tick, item, record)
        else:
            act(tick, item, raw, kind, approval=record)
        work.refresh_issue_turn(tick.conn, item["id"], at=tick.at)


def next_action(tick, item):
    for row in tick.conn.execute("""
        SELECT id FROM agent_action WHERE work_item_id = ? AND result IS NULL AND kind IN ('PLAN_ISSUE', 'WORK_ISSUE')
    """, (item["id"],)).fetchall():
        tick.start_artifacts(row["id"])
        tick.finish(row["id"], "FAILED", "The previous issue action ended before recording a result.")
    if answers := tick._answers(item):
        return 0, "ANSWER", answers[0]
    if item["state"] == "NOT_FOR_AGENT":
        return None
    if tick.conn.execute("""
        SELECT 1 FROM escalation WHERE work_item_id = ? AND
          (state = 'OPEN' OR json_extract(context, '$.wait_day') = ?)
    """, (item["id"], tick.day.isoformat())).fetchone():
        return None
    latest = tick.conn.execute("""
        SELECT * FROM agent_action WHERE work_item_id = ? AND kind = 'WORK_ISSUE' ORDER BY id DESC LIMIT 1
    """, (item["id"],)).fetchone()
    if latest and latest["result"] == "PREPARED":
        return 1, "DELIVER", dict(latest)
    if latest and latest["result"] == "PUSHED":
        return None
    approved = approved_plan(tick, item)
    limit_answered = latest and tick.conn.execute("""
        SELECT 1 FROM escalation WHERE action_id = ? AND kind = 'LIMIT' AND state = 'ANSWERED'
    """, (latest["id"],)).fetchone()
    if approved and (not latest or latest["result"] == "FAILED" or limit_answered):
        return 2, "WORK_ISSUE", approved
    if item["state"] == "NEW":
        return 3, "PLAN_ISSUE", None
    return None


def approved_plan(tick, item):
    row = tick.conn.execute("""
        SELECT e.*, a.choice, a.text FROM escalation e JOIN escalation_answer a ON a.escalation_id = e.id
        WHERE e.work_item_id = ? AND e.kind = 'PLAN' AND e.state = 'ANSWERED'
        ORDER BY e.id DESC LIMIT 1
    """, (item["id"],)).fetchone()
    return dict(row) if row and work.answer_choice("PLAN", row["choice"]) in {"approve", "change the plan"} else None


def trusted_authors(tick, item):
    owners, _ = work.owner_logins(tick.conn, item["project_id"])
    team = {actor for actor, (_, trusted) in work._team(tick.conn, item["project_id"]).items() if trusted}
    return team | owners


def issue_input(tick, item, raw):
    dismissed = work.agent_control(tick.conn, item)["dismissed"]
    return dict(
        number=item["number"], title=item["title"], url=item["url"], body=raw.get("body") or "",
        comments=[dict(body=e["body"], url=e["url"]) for e in work.agent_events(tick.conn, item)
                  if e["kind"] == "COMMENT" and e["trusted"] and not e["agent_reply"]
                  and not {str(e["id"]), e["github_id"]}.intersection(dismissed)
                  and e["github_id"] not in raw.get("deleted_inputs", ())],
        links=[dict(row) for row in tick.conn.execute("""
            SELECT kind, to_kind, to_number, to_url, src_url FROM work_link
            WHERE from_source_id = ? AND from_kind = 'ISSUE' AND from_number = ? AND gone_at IS NULL
        """, (item["source_id"], item["number"]))],
    )


def act(tick, item, raw, kind, *, response=None, approval=None, owner_text=""):
    response = response or approval
    action_id = tick.action(item, kind, answer=response)
    tick.start_artifacts(action_id)
    attempt = IssueAttempt(tick, action_id, dict(item), [], kind)
    try:
        stopped = decide.blocked_before_action(kind=kind, fork=False, stacked=False, events=(),
                                               attempts=tick.attempts(item, kind) - 1, budget=tick.budget(),
                                               max_attempts=tick.attempt_limit())
        if stopped:
            escalation, rule, reason = stopped
            tick.finish(action_id, "ESCALATED", reason, check_result="NOT_STARTED")
            tick.escalate(item, action_id, escalation, reason, rule=rule)
            return
        write_item(tick.conn, item["id"])
        if login(raw.get("user")) not in trusted_authors(tick, item):
            attempt.escalate("RULE", "The issue was opened by someone outside the project team.", "R-W6 case 4")
            return
        inputs = issue_input(tick, item, raw)
        if owner_text:
            inputs["owner_answer"] = owner_text
        attempt.run_issue(inputs, approval)
    except (BranchRefused, ValueError) as exc:
        attempt.escalate("RULE", str(exc), "R-W11")
    except (GitError, GitHubError, OSError) as exc:
        tick.finish(action_id, "FAILED", str(exc))
    finally:
        if response:
            tick._close(response)


class IssueAttempt(Attempt):
    def model_call(self, inputs, **kwargs):
        if self.kind == "PLAN_ISSUE":
            return plan.act(self.tick.model, inputs, **kwargs)
        task = ("Implement the approved issue plan within its listed files. Follow the owner's stated changes "
                "and report any uncertainty. Leave the plan field empty in the report.")
        return (self.tick.model or editor.call)(task, inputs, **kwargs)

    def run_issue(self, inputs, approval):
        item = self.item
        if approval:
            context = json.loads(approval["context"])
            self.plan = plan.edit(editor.Plan.model_validate(context.get("plan")), approval["text"])
            if problem := plan.rule(self.plan, item):
                self.escalate("RULE", problem, "R-W6 case 8", prepared=plan.display(self.plan),
                              context={"plan": self.plan.model_dump()})
                return
            self.allowed = set(self.plan.files)
            inputs["plan"] = self.plan.model_dump()
            inputs["allowed_files"] = sorted(self.allowed)
            slug = re.sub(r"[^a-z0-9]+", "-", item["title"].lower()).strip("-")[:60].rstrip("-") or "issue"
            item["head"] = f"{item['branch_prefix']}{item['number']}-{slug}"
        with self.tick.read_client(self.id) as gh:
            base = gh.json(f"/repos/{item['repository']}").get("default_branch")
            if not isinstance(base, str) or not base:
                raise GitError("The repository did not report a default branch.")
        sha = self.tree.prepare_issue(base)
        self.tick.conn.execute("UPDATE agent_action SET start_sha = ?, branch = ? WHERE id = ?",
                               (sha, item["head"], self.id))
        if not approval:
            inputs["files"] = sorted(self.tree.visible_files())
        budget = self.tick.budget()
        for number in (1, 2) if approval else (1,):
            result = self.model(inputs, number, budget)
            if result is None:
                return
            report, charged = result
            if not approval:
                self.propose(report)
                return
            try:
                self.validate(report, approval)
            except RetryCheck as exc:
                budget = min(_cents(budget - charged), self.tick.budget())
                if number == 1 and budget >= 0.01:
                    inputs["retry"] = str(exc)
                    continue
                if exc.check == "markers":
                    self.escalate("UNSURE", str(exc), "R-W6 case 1")
                else:
                    self.fail_checks(str(exc))
            return

    def propose(self, report):
        item = self.item
        context = {"url": item["url"]}
        if self.tree.changed_paths() or self.tree.head() != item["head_sha"]:
            self.escalate("RULE", "The planning work tree changed during the read-only call.", "R-W6 case 1")
        elif report is None or report.outcome == "UNSURE" or report.doubts or report.inputs or report.conflicts:
            doubt = report.doubts[0] if report and report.doubts else None
            self.escalate("UNSURE", doubt.about if doubt else "The issue plan did not pass validation.", "R-W6 case 1",
                          choices=doubt.options if doubt else (), recommended=doubt.recommended if doubt else 0,
                          context=context)
        elif report.plan:
            prepared = plan.display(report.plan)
            context["plan"] = report.plan.model_dump()
            if problem := plan.rule(report.plan, item):
                self.escalate("RULE", problem, "R-W6 case 8", context=context, prepared=prepared)
            else:
                self.escalate("PLAN", "Approve the proposed issue plan?", context=context, prepared=prepared)
        elif report.outcome == "NO_CHANGE":
            self.escalate("CLOSE", "No code change is needed. Post the drafted comment?", "R-W6 case 8",
                          context=context, prepared=report.summary)
        else:
            self.escalate("UNSURE", "The model did not provide a plan.", "R-W6 case 1", context=context)

    def complete(self, report, changes, allowed, answer):
        if not changes or report.outcome != "CHANGED":
            self.escalate("UNSURE", "The issue work did not produce a reported change.", "R-W6 case 1")
            return
        current = write_item(self.tick.conn, self.item["id"])
        if self.tree.head() != self.item["head_sha"]:
            raise HeadMoved("The issue work tree moved before commit.")
        sha = self.tree.commit(self.id, _closing_safe(report.summary), [self.item["url"]])
        if self.tree.diff(sha)[1] != (self.folder / "diff.patch").read_bytes():
            raise GitError("The issue commit differs from the checked diff.")
        _json_file(self.folder / "output" / "checked.json", {
            "plan": self.plan.model_dump(), "base": self.item["base"], "check_command": self.item["check_command"],
            "check_network": self.item["check_network"],
        })
        tick = self.tick
        with transaction(tick.conn):
            original = tick._action_row(self.id)["answers_escalation_id"]
            if original and original != answer["id"]:
                tick._close({"id": original})
            tick.conn.execute("""
                UPDATE agent_action SET prepared_sha = ?, answers_escalation_id = ? WHERE id = ?
            """, (sha, answer["id"], self.id))
            tick.finish(self.id, "PREPARED", report.summary)
            if current["mode"] == "ASK":
                tick.escalate(self.item, self.id, "APPROVE_PUSH", "Push the checked change and open a draft PR?",
                              prepared=str(self.folder / "diff.patch"))
            tick._close(answer)
        if current["mode"] == "AUTO":
            deliver(tick, self.item, tick._action_row(self.id))

    def escalate(self, kind, reason, rule="", **options):
        # Issue diffs must stay within the approved plan and current size limits.
        if kind == "RULE" and rule == "R-W6 case 3":
            options.pop("choices", None)
        super().escalate(kind, reason, rule, **options)


def answer(tick, item, raw, escalation):
    kind = escalation["kind"]
    choice = work.answer_choice(kind, escalation["choice"])
    text = (escalation["text"] or escalation["choice"].partition(":")[2]).strip()
    action = tick._action_row(escalation["action_id"])
    if kind == "PLAN" and choice in ("approve", "change the plan"):
        act(tick, item, raw, "WORK_ISSUE", approval=dict(escalation, text=text))
    elif kind == "APPROVE_PUSH" and choice == "push" and action:
        deliver(tick, item, action, approval=escalation)
    elif kind == "CLOSE" and choice == "post it":
        post_close(tick, item, escalation, text or escalation["prepared"])
    elif choice in ("not for agent", "not for the agent", "keep it open", "ignore this input", "drop it", "i'll do it myself"):
        if action and action["result"] == "PREPARED":
            tick.finish(action["id"], "ABANDONED", "The owner dropped the prepared change.")
        tick._close(escalation)
    elif kind == "LIMIT":
        tick.answer(item, raw, [], escalation)
    elif (text and choice in work.INSTRUCTION_CHOICES
          or kind == "UNSURE" and choice not in work.INSTRUCTION_CHOICES):
        text = text or escalation["choice"]
        if action and action["result"] == "PREPARED":
            tick.finish(action["id"], "ABANDONED", "The owner requested a revision.")
        approved = approved_plan(tick, item)
        if action and action["kind"] == "WORK_ISSUE" and approved:
            act(tick, item, raw, "WORK_ISSUE", response=escalation, approval=approved, owner_text=text)
        else:
            act(tick, item, raw, "PLAN_ISSUE", response=escalation, owner_text=text)
    else:
        tick._close(escalation)
        tick.escalate(item, escalation["action_id"], "RULE", "This answer cannot be applied to the issue.",
                      rule="R-W11")


def _closing_safe(text):
    # Only the explicit footer may become a GitHub closing directive.
    return re.sub(r"(?i)\b(close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?=\s*:?\s*(?:#|https?://|[\w.-]+/[\w.-]+#))",
                  lambda match: match[0][0] + "\u200b" + match[0][1:], text)


def _fresh_issue(tick, item, gh):
    item = write_item(tick.conn, item["id"])
    owners, _ = work.owner_logins(tick.conn, item["project_id"])
    raw = gh.json(f"/repos/{item['repository']}/issues/{item['number']}")
    if (raw.get("number") != item["number"] or raw.get("state") != "open" or "pull_request" in raw
            or not owner_issue(raw, owners)):
        raise BranchRefused("GitHub did not confirm that this issue is open and assigned to the owner.")
    if login(raw.get("user")) not in trusted_authors(tick, item):
        raise BranchRefused("The issue author is no longer on the project team.")
    return item


def deliver(tick, item, action, *, approval=None):
    if action["result"] != "PREPARED":
        if approval:
            tick._close(approval)
        return
    try:
        checked = json.loads((tick.folder(action["id"]) / "output" / "checked.json").read_text())
        fresh = write_item(tick.conn, item["id"])
        delivery_item = dict(fresh, base=checked["base"], head=action["branch"], head_sha=action["start_sha"])
        tree = tick.tree_factory(tick.config, delivery_item, deadline=tick.deadline)
        with tick.read_client(action["id"]) as gh:
            _deliver(tick, fresh, action, checked, tree, gh, approval)
    except (HeadMoved, BranchRefused, GitHubNotFound) as exc:
        tick.finish(action["id"], "ABANDONED", str(exc))
        if approval:
            tick._close(approval)
        tick.escalate(item, action["id"], "RULE", str(exc), rule="R-W11")
    except (GitError, GitHubError, PostError, OSError, ValueError) as exc:
        tick.note(action["id"], f"Issue delivery pending: {exc}")
    else:
        if approval:
            tick._close(approval)


def _deliver(tick, item, action, checked, tree, gh, approval):
    issue_plan = editor.Plan.model_validate(checked["plan"])
    branch, base, sha = action["branch"], checked["base"], action["prepared_sha"]
    repo = item["repository"]
    _fresh_issue(tick, item, gh)
    if not action["pushed_sha"]:
        changes, patch = tree.diff(sha)
        if (plan.rule(issue_plan, item) or decide.protected_paths(changes, item)
                or decide.diff_rule(changes, set(issue_plan.files), max_files=item["max_files"], max_lines=item["max_lines"])
                or patch != (tick.folder(action["id"]) / "diff.patch").read_bytes()
                or any(checked[key] != item[key] for key in ("check_command", "check_network"))):
            raise BranchRefused("The checked issue change no longer meets the source settings.")
        if item["mode"] == "ASK" and not approval and tree.remote_head() != sha:
            tick.escalate(item, action["id"], "APPROVE_PUSH", "Push the checked change and open a draft PR?",
                          prepared=str(tick.folder(action["id"]) / "diff.patch"))
            return
        tree.push_issue(tick.conn, gh, action, approval_id=approval["id"] if approval else None)
        tick.conn.execute("UPDATE agent_action SET pushed_sha = ? WHERE id = ?", (sha, action["id"]))
    if tree.remote_head() != sha:
        raise HeadMoved("The issue branch moved before opening its draft pull request.")
    fresh = _fresh_issue(tick, item, gh)
    if not branch.startswith(f"{fresh['branch_prefix']}{item['number']}-"):
        raise BranchRefused("The branch prefix changed before opening the draft pull request.")
    if gh.json(f"/repos/{repo}").get("default_branch") != base:
        raise HeadMoved("The default branch changed before opening the draft pull request.")
    footer = f"Closes #{item['number']}\n\nOpened by PMD agent"
    matches = gh.paged(f"/repos/{repo}/pulls", {"state": "all", "head": f"{repo.split('/')[0]}:{branch}", "base": base})
    existing = next((pr for pr in matches if (pr.get("head") or {}).get("ref") == branch
                     and (pr.get("base") or {}).get("ref") == base), None)
    if existing and ((existing.get("head") or {}).get("sha") != sha or not decide.pull_repository(existing, repo)):
        raise BranchRefused("Another pull request already uses the issue branch.")
    if not existing:
        writer = GitHubWriter(tick.conn, tick.config.data_dir, transport=tick.transport)
        existing = writer.open_draft(action["id"], item["id"], head=branch, base=base, title=item["title"],
                                     body=f"{_closing_safe(plan.display(issue_plan))}\n\n{footer}")
    number = existing.get("number")
    if type(number) is not int or number < 1:
        raise PostError("GitHub did not return the draft pull request number.")
    url = item_url(repo, "PR", number)
    with transaction(tick.conn):
        tick.conn.execute("UPDATE agent_action SET reply_urls = ? WHERE id = ?", (json.dumps([url]), action["id"]))
        tick.finish(action["id"], "PUSHED", f"{action['summary']} · Draft PR #{number}")
        _record_pull(tick, item, existing, branch, base, sha, url)


def _record_pull(tick, item, pr, branch, base, sha, url):
    # The pulls feed will hydrate reviews and CI on its next read.
    owners, _ = work.owner_logins(tick.conn, item["project_id"])
    if pr.get("state") != "open" or not owner_pull(pr, owners) or not decide.pull_repository(pr, item["repository"]):
        return
    source = tick.conn.execute("SELECT * FROM source WHERE id = ?", (item["source_id"],)).fetchone()
    row = dict(number=pr["number"], state="OPEN", title=pr.get("title") or item["title"], src_url=url, draft=pr.get("draft", True),
               head=branch, base=base, head_sha=(pr.get("head") or {}).get("sha") or sha, merge_status=_merge_status(pr),
               checks_state="PENDING", review_state="NONE", ci_unread=False, approved_head=False)
    work.update_item(tick.conn, source, row, {"pr": pr}, "PR", owners, [], tick.at)
    details = json.loads(item["details"])
    details["closing_pr"] = dict(source_key=item["source_key"], repository=item["repository"], number=pr["number"],
                                 title=row["title"], url=url, state="DRAFT")
    tick.conn.execute("UPDATE work_item SET details = ? WHERE id = ?", (json.dumps(details), item["id"]))


def post_close(tick, item, escalation, body):
    previous = tick.conn.execute("""
        SELECT a.id FROM agent_action a JOIN work_reply r ON r.action_id = a.id
        WHERE a.answers_escalation_id = ? AND a.kind = 'SEND_REPLY'
    """, (escalation["id"],)).fetchone()
    if previous:
        action_id = previous["id"]
    else:
        with transaction(tick.conn):
            action_id = tick.action(item, "SEND_REPLY", answer=escalation)
            tick.start_artifacts(action_id)
            tick.queue_reply(action_id, None, body)
    action = tick._action_row(action_id)
    try:
        with tick.read_client(action_id) as gh:
            _fresh_issue(tick, item, gh)
            row = tick.conn.execute("SELECT * FROM work_reply WHERE action_id = ?", (action_id,)).fetchone()
            writer = GitHubWriter(tick.conn, tick.config.data_dir, transport=tick.transport)
            url = row["sent_url"]
            if url is None:
                url = tick.post_reply(item, action, gh, writer, row, None)
        with transaction(tick.conn):
            tick.conn.execute("UPDATE work_reply SET sent_url = ? WHERE action_id = ?", (url, action_id))
            tick.conn.execute("UPDATE agent_action SET reply_urls = ? WHERE id = ?", (json.dumps([url] if url else []), action_id))
            tick.finish(action_id, "NO_CHANGE", "Posted the approved closing comment.")
            tick._close(escalation)
    except (BranchRefused, GitHubNotFound) as exc:
        tick.finish(action_id, "ABANDONED", str(exc))
        tick._close(escalation)
        tick.escalate(item, action_id, "RULE", str(exc), rule="R-W11")
    except (GitError, GitHubError, OSError, PostError, WriteRefused) as exc:
        tick.note(action_id, f"Closing comment pending: {exc}")
