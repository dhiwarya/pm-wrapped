"""WK-3 through WK-7, after the pulls or issues feed publishes its observations."""

import json
import math
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from ..adapters.github import merge_observation
from ..data import retention, work
from ..data.db import transaction
from ..model import editor
from ..run.lock import Busy, exclusive
from ..sources.git import GitError, SECRET_NAME
from ..sources.github import GitHubError, GitHubNotFound, GitHubRateLimit, login, owner_pull, read_token
from . import activity, decide, queue, state
from .actions import chat, checks, conflict, review
from .tree import BranchRefused, HeadMoved, WorkTree
from .writer import GitHubWriter, PostError, WriteRefused, write_item, write_token_available

ACTION_MODULE = {"RESOLVE_CONFLICT": conflict, "APPLY_INPUT": review, "FIX_CHECKS": checks, "CHAT": chat}
EDIT_ANSWER = {"do it this way", "change it", "try again with"}
SELF_ANSWER = {"i'll do it myself", "i'll answer myself"}
OPTIONS = {
    "UNSURE": ["Do it this way: …", "I'll do it myself"],
    "RULE": ["Do it this way: …", "Ignore this input", "I'll do it myself"],
    "QUESTION": ["Send", "I'll answer myself"],
    "APPROVE_PUSH": ["Push", "Change it: …", "Drop it"],
    "APPROVE_MERGE": ["Merge", "Not now"],
    "CHECKS": ["Try again with: …", "I'll do it myself"],
    "LIMIT": ["Wait for tomorrow", "Raise today's limit to …"],
    "PLAN": ["Approve", "Change the plan: …", "Not for the agent"],
    "CLOSE": ["Post it", "Keep it open"],
}


def _safe_text(value):
    return checks.TOKEN.sub(b"[redacted]", str(value).encode("utf-8", "replace")).decode()


def _json_file(path, value):
    path.write_text(json.dumps(value, ensure_ascii=True, indent=2), encoding="utf-8")


def _is_input_path(path):
    return path == ".pmd-input" or path.startswith(".pmd-input/")


def _own_paths(head_paths, base_paths, conflicts):
    return (head_paths & base_paths) | conflicts


def _own_changes(tree, changes, merged_base, *, end=None, conflicts=frozenset()):
    if merged_base is None:
        return changes.keys(), changes
    base_changes = tree.diff_changes(merged_base, end)
    paths = _own_paths(changes.keys(), base_changes.keys(), conflicts)
    counted = {}
    for path in changes.keys() & paths:
        # A conflict resolved to the base version has zero changed lines against it.
        head_lines, base_lines = changes[path], base_changes.get(path, 0)
        counted[path] = None if head_lines is None or base_lines is None else min(head_lines, base_lines)
    return paths, counted


def _merge_status(pr):
    status = pr.get("mergeable_state") or "unknown"
    if pr.get("mergeable") is False:
        return "dirty"
    return "unknown" if status == "clean" and pr.get("mergeable") is not True else status


@dataclass
class WorkCycle:
    remaining: int | None = None
    deadline: float | None = None
    rate_limit: GitHubRateLimit | None = None


class WorkTick:
    def __init__(self, conn, config, tick_id, now, github_factory, *, model=None, transport=None, tree_factory=WorkTree,
                 cycle=None):
        self.conn, self.config, self.tick_id = conn, config, tick_id
        self.now, self.at = now, work.stamp(now)
        self.started = time.monotonic()
        self.cycle = cycle if cycle is not None else WorkCycle()
        if self.cycle.remaining is None:
            self.cycle.remaining = int(work.setting(conn, "agent_actions_per_tick"))
        if self.cycle.deadline is None:
            self.cycle.deadline = time.monotonic() + 720
        self.deadline = self.cycle.deadline
        self.day = now.date()
        self.github_factory = github_factory
        self.token = read_token(config.data_dir / "secrets" / "github-token")
        self.model = model
        self.transport, self.tree_factory = transport, tree_factory

    @contextmanager
    def read_client(self, action_id):
        def log(method, host, path, status):
            work.log_request(self.conn, tick_id=self.tick_id, action_id=action_id,
                             method=method, host=host, path=path, status=status)
        with closing(self.github_factory(self.token, log)) as client:
            try:
                yield client
            finally:
                if rate_limit := getattr(client, "rate_limit", None):
                    self.cycle.rate_limit = rate_limit

    def budget(self):
        daily, spent, _ = queue.spend(self.conn, self.now)
        return queue.budget(self.conn, daily, spent)

    def attempts(self, item, kind):
        return queue.attempts(self.conn, item, kind, self.now)

    def attempt_limit(self):
        return queue.attempt_limit(self.conn)

    def take_slot(self):
        if self.cycle.remaining <= 0 or time.monotonic() >= self.deadline:
            return False
        self.cycle.remaining -= 1
        return True

    def action(self, item, kind, events=(), answer=None, *, selection=None, pr_version=""):
        model_free = kind == "SEND_REPLY" or kind in decide.GITHUB_ACTIONS
        model = selection or ({"provider": "", "model": ""} if model_free else work.agent_model(self.conn))
        step = {"SEND_REPLY": "Posting replies", "UPDATE_BRANCH": "Asking GitHub to update the branch",
                "MERGE": "Checking merge requirements"}.get(kind, "Preparing the work tree")
        at = work.stamp(self.now + timedelta(seconds=time.monotonic() - self.started))
        return self.conn.execute("""
            INSERT INTO agent_action(work_item_id, tick_id, kind, answers_event_ids, answers_escalation_id,
                                     started_at, start_sha, branch, provider, model, step, pr_version)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
        """, (item["id"], self.tick_id, kind, json.dumps([event["id"] for event in events]),
              answer["id"] if answer else None, at, item["head_sha"], item["head"], model["provider"], model["model"],
              step, pr_version)).fetchone()[0]

    def folder(self, action_id):
        return self.config.data_dir / "actions" / str(action_id)

    def start_artifacts(self, action_id):
        folder = self.folder(action_id)
        for subdir in ("input", "output"):
            (folder / subdir).mkdir(parents=True, mode=0o700, exist_ok=True)
        for name in ("action.log", "check.log", "diff.patch"):
            (folder / name).touch(mode=0o600, exist_ok=True)
        return folder

    def note(self, action_id, message):
        with (self.folder(action_id) / "action.log").open("a", encoding="utf-8") as log:
            log.write(_safe_text(message) + "\n")

    def finish(self, action_id, result, summary, *, check_result=None, chat_body=None):
        action = self.conn.execute("""
            SELECT id, work_item_id, prepared_sha FROM agent_action WHERE id = ? AND kind = 'CHAT'
        """, (action_id,)).fetchone()
        with transaction(self.conn) if action else nullcontext():
            self.conn.execute("""
                UPDATE agent_action SET result = ?, summary = ?, ended_at = ?,
                  check_result = coalesce(?, check_result) WHERE id = ?
            """, (result, _safe_text(summary), work.stamp(), check_result, action_id))
            if action:
                if action["prepared_sha"] and result in ("FAILED", "ABANDONED", "ESCALATED"):
                    self.chat_reply(action, self.checked_chat_reply(action_id), status=summary, update=True)
                else:
                    self.chat_reply(action, chat_body or summary)
        self.note(action_id, f"{result} {summary}")

    def checked_chat_reply(self, action_id):
        try:
            path = self.folder(action_id) / "output" / "checked.json"
            return json.loads(path.read_text()).get("reply", "")
        except (OSError, ValueError):
            return ""

    def chat_reply(self, action, body, *, status="", update=False):
        body = _safe_text(body).replace("\x00", "").strip()
        status = _safe_text(status).replace("\x00", "").strip()[:work.CHAT_MAX_LENGTH]
        if body and status:
            body = f"{body[:max(0, work.CHAT_MAX_LENGTH - len(status) - 2)]}\n\n{status}".strip()
        body = (body or status)[:work.CHAT_MAX_LENGTH].rstrip()
        body = body or "The action ended without a message."
        existing = self.conn.execute("""
            SELECT id FROM work_chat WHERE work_item_id = ? AND action_id = ? AND role = 'AGENT'
        """, (action["work_item_id"], action["id"])).fetchone()
        if not existing:
            work.add_chat_message(self.conn, action["work_item_id"], "AGENT", body, action_id=action["id"])
        elif update:
            self.conn.execute("UPDATE work_chat SET body = ? WHERE id = ?", (body, existing["id"]))

    def escalate(self, item, action_id, kind, question, *, rule="", context=None, prepared="", choices=(), recommended=0):
        details = {"head_sha": item["head_sha"], **(context or {})}
        options = list(dict.fromkeys([*choices, *OPTIONS[kind]]))
        if choices:
            recommended = options.index(choices[recommended])
        action = self._action_row(action_id)
        if action and action["answers_escalation_id"]:
            self._close({"id": action["answers_escalation_id"]})
        chat_push = kind == "APPROVE_PUSH" and action and action["kind"] == "CHAT"
        if chat_push:
            details["chat"] = 1
        row = self.conn.execute("""
            SELECT * FROM escalation WHERE work_item_id = ? AND kind = ? AND state = 'OPEN'
              AND (kind <> 'APPROVE_PUSH' OR (
                  CASE WHEN json_extract(context, '$.chat') = 1 THEN action_id = ? ELSE ? END))
        """, (item["id"], kind, action_id if chat_push else None, not chat_push)).fetchone()
        if row:
            prior = json.loads(row["context"])
            cases = [*prior.get("cases", []), {"question": _safe_text(question), "rule": rule, **details}]
            ids = set(prior.get("event_ids", ())) | set(details.get("event_ids", ()))
            prior.update(cases=cases, event_ids=sorted(ids))
            self.conn.execute("UPDATE escalation SET context = ? WHERE id = ?", (json.dumps(prior), row["id"]))
            return
        self.conn.execute("""
            INSERT INTO escalation(work_item_id, action_id, kind, rule, question, context, options, recommended,
                                   prepared, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (item["id"], action_id, kind, rule, _safe_text(question), json.dumps(details), json.dumps(options),
              recommended, prepared, work.stamp()))

    def _stacked(self, item):
        return queue.stacked(self.conn, item)

    def _close(self, escalation, state="ANSWERED"):
        self.conn.execute("UPDATE escalation SET state = ?, closed_at = ? WHERE id = ? AND state = 'OPEN'",
                          (state, work.stamp(), escalation["id"]))

    def step(self, action_id, label):
        # The tick's autocommit connection publishes each distinct stage immediately.
        self.conn.execute("UPDATE agent_action SET step = ? WHERE id = ? AND step <> ?", (label, action_id, label))

    def credential_block(self, item, action_id, patch, *, prepared=False):
        if hit := decide.credential_in_diff(patch):
            path, line = hit
            outcome = "Nothing was pushed." if prepared else "Nothing was committed."
            reason = f"The change contains something that looks like a credential in {path}:{line}. {outcome}"
            (self.folder(action_id) / "diff.patch").write_bytes(b"")
            action = self._action_row(action_id)
            event_ids = json.loads(action["answers_event_ids"])
            with transaction(self.conn) if action["kind"] == "CHAT" else nullcontext():
                self.finish(action_id, "ESCALATED", reason)
                self.escalate(item, action_id, "RULE", reason, rule="Credential scan", context={"event_ids": event_ids})
            return True
        return False

    def observed_items(self, observed):
        for (source_id, number), payload in observed.items():
            raw = self.conn.execute("SELECT id FROM work_item WHERE source_id = ? AND number = ? AND kind = 'PR'",
                                    (source_id, number)).fetchone()
            if not raw or not (item := work.agent_item(self.conn, raw["id"])):
                continue
            owners, _ = work.owner_logins(self.conn, item["project_id"])
            if not owner_pull(payload["pr"], owners):
                continue
            yield item, payload

    def run(self, observed, *, before_action=None):
        self._recover(observed)
        skipped = set()
        refreshed = set()
        deferred = set()
        while self.cycle.remaining > 0 and time.monotonic() < self.deadline:
            payloads = {item["id"]: payload for item, payload in self.observed_items(observed)}
            for candidate in queue.candidates(self.conn, self.now, item_ids=payloads):
                if not candidate.take_slot:
                    continue
                item, kind = candidate.item, candidate.kind
                if item["id"] in deferred or (item["id"], kind) in skipped:
                    continue
                control = work.agent_control(self.conn, item)
                if control["paused"] or control["owner_takes"]:
                    continue
                if time.monotonic() >= self.deadline:
                    return
                if before_action is not None and not before_action(item):
                    # Re-select using the refreshed observations. A second refusal
                    # defers the PR to the next cycle without spending an action slot.
                    if item["id"] in refreshed:
                        deferred.add(item["id"])
                    refreshed.add(item["id"])
                    break
                if not self.take_slot():
                    return
                if kind == "ANSWER":
                    self.answer(item, payloads[item["id"]], candidate.events, candidate.record)
                elif kind == "SEND_REPLY":
                    self.retry_replies(item, candidate.record)
                elif kind == "CHAT":
                    self.act(item, payloads[item["id"]], kind, candidate.events, message=candidate.record)
                elif kind in decide.GITHUB_ACTIONS:
                    if not self.act_on_github(item, payloads[item["id"]], kind):
                        skipped.add((item["id"], kind))
                        self.cycle.remaining += 1
                        continue
                else:
                    self.act(item, payloads[item["id"]], kind, candidate.events)
                if fresh := work.agent_item(self.conn, item["id"]):
                    work.refresh_pr_turn(self.conn, fresh, at=self.at, mode=fresh["mode"])
                if self.cycle.remaining == 0:
                    return
            else:
                return

    def _recover(self, observed):
        # A process can exit after starting delivery but before saving the result.
        for action in self.conn.execute("""
            SELECT a.*, w.source_id, w.number FROM agent_action a JOIN work_item w ON w.id = a.work_item_id
            JOIN source_agent s ON s.source_id = w.source_id
            WHERE a.result IS NULL AND w.kind = 'PR' AND s.mode IN ('ASK', 'AUTO')
        """).fetchall():
            payload = observed.get((action["source_id"], action["number"]))
            if not payload:
                continue
            self.start_artifacts(action["id"])
            head = (payload["pr"].get("head") or {}).get("sha")
            if action["kind"] in decide.GITHUB_ACTIONS:
                self.recover_github_action(action, payload["pr"])
            elif action["pushed_sha"] or (action["prepared_sha"] and head == action["prepared_sha"]):
                pushed_sha = action["pushed_sha"] or head
                if action["kind"] == "APPLY_INPUT" and head == pushed_sha:
                    if item := work.agent_item(self.conn, action["work_item_id"]):
                        self.rerequest_review(item, action, payload["pr"])
                self.pushed(action, pushed_sha)
            elif (action["kind"] == "CHAT" and action["prepared_sha"] and action["step"] == "Pushing"
                  and head == action["start_sha"] and self.conn.execute("""
                      SELECT 1 FROM escalation e JOIN escalation_answer r ON r.escalation_id = e.id
                      WHERE e.action_id = ? AND e.kind = 'APPROVE_PUSH' AND e.state = 'OPEN'
                  """, (action["id"],)).fetchone()):
                self.finish(action["id"], "PREPARED", action["summary"])
            else:
                self.finish(action["id"], "FAILED", "The previous action ended before recording a result.")
            if action["kind"] == "CHAT":
                if item := work.agent_item(self.conn, action["work_item_id"], include_off=True):
                    self._remove_finished_chat_tree(item, self._action_row(action["id"]))

    def recover_github_action(self, action, pr):
        status = self.conn.execute("""
            SELECT status FROM work_request WHERE action_id = ? AND method = 'PUT' ORDER BY rowid DESC LIMIT 1
        """, (action["id"],)).fetchone()
        status = status[0] if status else None
        if action["kind"] == "MERGE" and status == 200 and (pr.get("merged_at") or pr.get("merged") is True):
            result, summary = "MERGED", f"Merged #{action['number']}."
        elif action["kind"] == "UPDATE_BRANCH" and status == 202:
            base = (pr.get("base") or {}).get("ref", "")
            result, summary = "PUSHED", f"Asked GitHub to update the branch with `{base}`"
        elif status in (405, 409, 422):
            result, summary = "NO_CHANGE", f"GitHub refused the write ({status})."
        else:
            result, summary = "FAILED", "The previous action ended before recording a result."
        if action["answers_escalation_id"]:
            self._close({"id": action["answers_escalation_id"]})
        self.finish(action["id"], result, summary)

    def act_on_github(self, item, payload, kind):
        pr = payload["pr"]
        if (pr.get("number") != item["number"] or pr.get("state") != "open"
                or not decide.pull_repository(pr, item["repository"])
                or (pr.get("head") or {}).get("ref") != item["head"]
                or (pr.get("base") or {}).get("ref") != item["base"]):
            return False
        try:
            fresh = write_item(self.conn, item["id"])
        except WriteRefused:
            return False
        details = json.loads(fresh["details"])
        if (any(fresh[key] != item[key] for key in ("repository", "head", "base", "head_sha"))
                or fresh["head_sha"] != (pr.get("head") or {}).get("sha")
                or bool(fresh["draft"]) != bool(pr.get("draft"))
                or details.get("merge_version") != merge_observation(payload)["merge_version"]):
            return False
        selected, answer, reason, _ = queue.next_github_action(self.conn, fresh, details, self.now)
        if selected != kind or reason:
            return False
        action_id = self.action(fresh, kind, answer=answer, pr_version=queue.pr_version(details))
        self.start_artifacts(action_id)
        writer = GitHubWriter(self.conn, self.config.data_dir, transport=self.transport)
        merging = kind == "MERGE"
        if merging and fresh["mode"] == "ASK" and not answer:
            question = f"Merge #{fresh['number']} into `{fresh['base']}`?"
            with transaction(self.conn):
                self.escalate(fresh, action_id, "APPROVE_MERGE", question, context={"base": fresh["base"]})
                self.finish(action_id, "ESCALATED", question)
            return True
        if answer:
            self._close(answer)
        try:
            if merging:
                self.step(action_id, "Merging on GitHub")
                result = writer.merge_pull(action_id, fresh)
                if result.get("merged") is not True:
                    self.finish(action_id, "NO_CHANGE", result.get("message") or "GitHub did not merge the pull request.")
                    return True
                self.finish(action_id, "MERGED", f"Merged #{fresh['number']} into `{fresh['base']}`.")
            else:
                writer.update_branch(action_id, fresh["id"], fresh["head_sha"])
                self.finish(action_id, "PUSHED", f"Asked GitHub to update the branch with `{fresh['base']}`")
        except PostError as exc:
            refused = exc.status in ((405, 409, 422) if merging else (422,))
            self.finish(action_id, "NO_CHANGE" if refused else "FAILED", str(exc))
            return True
        except (WriteRefused, OSError) as exc:
            self.finish(action_id, "FAILED", str(exc))
            return True
        if merging and fresh["delete_branch"]:
            try:
                with self.read_client(action_id) as gh:
                    writer.delete_merged_branch(action_id, fresh["id"], reader=gh)
                self.note(action_id, f"Deleted branch {fresh['head']}.")
            except (GitHubError, PostError, ValueError, OSError) as exc:
                self.note(action_id, f"Branch kept: {exc}")
        return True

    def act(self, item, payload, kind, events, *, answer=None, owner_text="", message=None):
        selection = work.agent_model(self.conn)
        with transaction(self.conn) if message else nullcontext():
            action_id = self.action(item, kind, events, answer, selection=selection)
            if message:
                self.conn.execute("UPDATE work_chat SET action_id = ? WHERE id = ?", (action_id, message["id"]))
        self.start_artifacts(action_id)
        work.refresh_pr_turn(self.conn, item, at=self.at, mode=item["mode"])
        self.note(action_id, f"{kind} at {item['head_sha']}")
        try:
            stopped = decide.blocked_before_action(
                kind=kind, fork=not decide.pull_repository(payload["pr"], item["repository"]),
                stacked=self._stacked(item), events=events,
                attempts=0 if answer is not None else self.attempts(item, kind), budget=self.budget(),
                max_attempts=self.attempt_limit(), provider=selection["provider"],
            )
            if stopped:
                escalation, rule, reason = stopped
                self.finish(action_id, "ESCALATED", reason, check_result="NOT_STARTED")
                self.escalate(item, action_id, escalation, reason, rule=rule, context={
                    "event_ids": [e["id"] for e in events], "input_urls": [e["url"] for e in events],
                })
                return
            if kind != "CHAT" and self._stacked(item):
                self.finish(action_id, "NO_CHANGE", "Waiting for the lower PR to resolve its conflict.", check_result="NOT_STARTED")
                return
            write_item(self.conn, item["id"])
            attempt = Attempt(self, action_id, item, events, kind, selection=selection)
            attempt.run(payload, owner_text, answer, message=message)
        except HeadMoved as exc:
            self.finish(action_id, "ABANDONED", str(exc))
        except BranchRefused as exc:
            with transaction(self.conn) if kind == "CHAT" else nullcontext():
                self.finish(action_id, "ESCALATED", str(exc))
                self.escalate(item, action_id, "RULE", str(exc), rule="R-W3")
        except (GitError, GitHubError, OSError, WriteRefused, ValueError) as exc:
            self.finish(action_id, "FAILED", str(exc))
            if kind == "FIX_CHECKS" and self.attempts(item, kind) >= self.attempt_limit():
                self.escalate(item, action_id, "CHECKS", "The attempts did not fix the checks.", rule="R-W8")
        finally:
            if kind == "CHAT":
                self._remove_finished_chat_tree(item, self._action_row(action_id))

    def _action_tree(self, item, action_id, kind, *, deadline):
        if kind == "CHAT":
            item = dict(item, chat_action_id=action_id)
        return self.tree_factory(self.config, item, deadline=deadline)

    def _remove_finished_chat_tree(self, item, action):
        if action["result"] in (None, "PREPARED"):
            return
        try:
            self._action_tree(item, action["id"], "CHAT", deadline=self.deadline).remove()
        except (GitError, OSError) as exc:
            self.note(action["id"], f"Work tree cleanup pending: {exc}")

    def _action_row(self, action_id):
        row = self.conn.execute("SELECT * FROM agent_action WHERE id = ?", (action_id,)).fetchone()
        return dict(row) if row else None

    def answer(self, item, payload, events, escalation):
        _, sep, inline = escalation["choice"].partition(":")
        choice = work.answer_choice(escalation["kind"], escalation["choice"])
        text = (escalation["text"] or (inline if sep else "")).strip()
        kind = escalation["kind"]
        action = self._action_row(escalation["action_id"])
        context = json.loads(escalation["context"])
        try:
            if ((choice == "push" and kind == "APPROVE_PUSH")
                    or (choice == "go ahead" and kind == "RULE" and escalation["rule"] == "R-W6 case 3")):
                if choice == "go ahead":
                    self._answer_rule(item, action, escalation)
                else:
                    self._answer_push(item, action, escalation)
            elif choice == "drop it" and kind == "APPROVE_PUSH" and action:
                if action["kind"] == "CHAT":
                    self._action_tree(item, action["id"], "CHAT", deadline=self.deadline).remove()
                else:
                    self.tree_factory(self.config, item).remove()
                self.finish(action["id"], "ABANDONED", "The owner dropped the prepared change.")
                self._close(escalation)
            elif choice in {"send", "send the drafted answer"} and kind == "QUESTION":
                self._answer_question(item, escalation, context, text)
            elif action and action["kind"] in ACTION_MODULE and (
                (choice in EDIT_ANSWER and text) or
                (kind == "UNSURE" and escalation["choice"] in json.loads(escalation["options"])
                 and choice not in EDIT_ANSWER | SELF_ANSWER)
            ):
                if action["result"] == "PREPARED":
                    self.finish(action["id"], "ABANDONED", "The owner requested a revision.")
                    if action["kind"] == "CHAT":
                        self._remove_finished_chat_tree(item, self._action_row(action["id"]))
                prior_ids = set(json.loads(action["answers_event_ids"]))
                trusted = [event for event in events if event["trusted"] and event["id"] in prior_ids]
                if escalation["rule"] == "R-W6 case 4":
                    work.mark_handled(self.conn, action["id"], prior_ids - {e["id"] for e in trusted})
                self.act(item, payload, action["kind"], trusted, answer=escalation, owner_text=text or escalation["choice"])
                self._close(escalation)
            elif choice in SELF_ANSWER or choice == "ignore this input" and kind == "RULE":
                if choice in {"ignore this input", "i'll answer myself"} and action:
                    work.mark_handled(self.conn, action["id"], context.get("event_ids", ()))
                self._close(escalation)
            elif choice == "wait for tomorrow" and kind == "LIMIT":
                self.conn.execute("UPDATE escalation SET context = ? WHERE id = ?",
                                  (json.dumps(dict(context, wait_day=self.day.isoformat())), escalation["id"]))
                self._close(escalation)
            elif kind == "LIMIT" and choice.startswith("raise today's limit to"):
                amount = text or choice.removeprefix("raise today's limit to").strip()
                if not re.fullmatch(r"\$?\d{1,8}(?:\.\d{1,2})?", amount) or float(amount.lstrip("$")) <= 0:
                    self._close(escalation)
                    self.escalate(item, escalation["action_id"], "LIMIT", "The owner's answer needs a dollar amount.")
                    return
                context.update(limit_day=self.day.isoformat(), daily_budget_usd=float(amount.lstrip("$")))
                self.conn.execute("UPDATE escalation SET context = ? WHERE id = ?", (json.dumps(context), escalation["id"]))
                self._close(escalation)
            else:
                self._close(escalation)
                self.escalate(item, escalation["action_id"], "RULE", "This answer cannot be applied to the current escalation.",
                              rule="R-W11", context={"event_ids": context.get("event_ids", ())})
        except (GitError, GitHubError, PostError, OSError, ValueError) as exc:
            if action:
                self.note(action["id"], f"Answer pending: {exc}")

    def _answer_push(self, item, action, escalation):
        if not action or not action["prepared_sha"] or action["result"] != "PREPARED":
            self._close(escalation)
            self.escalate(item, escalation["action_id"], "RULE", "The checked commit is no longer available.", rule="R-W11")
            return
        if action["start_sha"] != item["head_sha"] or action["branch"] != item["head"]:
            self.finish(action["id"], "ABANDONED", "The remote PR head moved before approval.")
            self._close(escalation)
            if action["kind"] == "CHAT":
                self._remove_finished_chat_tree(item, self._action_row(action["id"]))
            return
        tree = self._action_tree(item, action["id"], action["kind"], deadline=self.deadline)
        try:
            self.deliver(item, action, tree, approved=escalation)
        except HeadMoved as exc:
            self.finish(action["id"], "ABANDONED", str(exc))
            self._close(escalation)
        except BranchRefused as exc:
            self.finish(action["id"], "ESCALATED", str(exc))
            self._close(escalation)
            self.escalate(item, action["id"], "RULE", str(exc), rule="R-W11")
        finally:
            if action["kind"] == "CHAT":
                self._remove_finished_chat_tree(item, self._action_row(action["id"]))

    def _answer_rule(self, item, action, escalation):
        if not action or action["result"] != "ESCALATED" or "Go ahead" not in json.loads(escalation["options"]):
            self._close(escalation)
            self.escalate(item, escalation["action_id"], "RULE", "This rule has no change available to approve.", rule="R-W11")
            return
        if action["start_sha"] != item["head_sha"] or action["branch"] != item["head"]:
            self.finish(action["id"], "ABANDONED", "The remote PR head moved before approval.")
            self._close(escalation)
            return
        fresh = self._authorize(item, action, approved=escalation)
        ids = set(json.loads(action["answers_event_ids"]))
        events = [e for e in work.agent_events(self.conn, fresh) if e["id"] in ids]
        attempt = Attempt(self, action["id"], fresh, events, action["kind"])
        try:
            if action["prepared_sha"]:
                self.deliver(fresh, action, attempt.tree, approved=escalation, override=True)
            else:
                attempt.confirm_rule(escalation)
        except HeadMoved as exc:
            self.finish(action["id"], "ABANDONED", str(exc))
            self._close(escalation)
        except RetryCheck as exc:
            self.finish(action["id"], "FAILED", str(exc), check_result="FAILED")
            self._close(escalation)
            self.escalate(item, action["id"], "CHECKS", "The approved change failed the source checks.", rule="R-W11")
        except (BranchRefused, OSError) as exc:
            self._close(escalation)
            self.escalate(item, action["id"], "RULE", str(exc), rule="R-W11")

    def _answer_question(self, item, escalation, context, text):
        event_id = context.get("event_id")
        body = text or context.get("draft_answer", "")
        if not event_id or not body:
            self._close(escalation)
            self.escalate(item, escalation["action_id"], "RULE", "The drafted answer is unavailable.", rule="R-W11")
            return
        action = self.conn.execute("SELECT * FROM agent_action WHERE answers_escalation_id = ? AND kind = 'SEND_REPLY'",
                                   (escalation["id"],)).fetchone()
        if action:
            action = dict(action)
        else:
            action_id = self.action(item, "SEND_REPLY", answer=escalation)
            action = self._action_row(action_id)
            self.start_artifacts(action_id)
            self.queue_reply(action_id, event_id, body)
        try:
            with self.read_client(action["id"]) as gh:
                self.post_replies(item, action, gh, expected_head=action["start_sha"])
        except (GitHubNotFound, HeadMoved, BranchRefused) as exc:
            self.finish(action["id"], "ABANDONED", str(exc))
            self._close(escalation)
            self.escalate(item, action["id"], "RULE", "The approved reply no longer applies.", rule="R-W11")
            return
        self._close(escalation)
        self.finish(action["id"], "NO_CHANGE", "Posted the owner's approved answer.")

    def queue_reply(self, action_id, event_id, body):
        body = _safe_text(body).strip()
        if not body.startswith("PMD agent:"):
            body = f"PMD agent: {body}"
        self.conn.execute("INSERT INTO work_reply(action_id, event_id, body) VALUES (?, ?, ?)", (action_id, event_id, body))

    def _authorize(self, item, action, *, approved, pushed=False):
        if time.monotonic() >= self.deadline:
            raise GitError("The work tick timed out before delivery.")
        if not write_token_available(self.config.data_dir):
            raise WriteRefused("GitHub write token is unavailable.")
        fresh = write_item(self.conn, item["id"])
        if any(fresh[field] != item[field] for field in ("repository", "base", "head")):
            raise HeadMoved("The PR target changed before delivery.")
        if fresh["mode"] == "ASK" and not approved and not pushed:
            raise WriteRefused("The owner must approve delivery in ASK mode.")
        if action["kind"] != "CHAT" and self._stacked(fresh):
            raise WriteRefused("The lower PR still has a conflict.")
        if pushed:
            return fresh
        current_events = {e["id"]: e for e in work.agent_events(self.conn, fresh)}
        control = work.agent_control(self.conn, fresh)
        deleted = json.loads(fresh["details"]).get("deleted_inputs", ())
        for event_id in json.loads(action["answers_event_ids"]):
            event = current_events.get(event_id)
            if (not event or not event["trusted"] or str(event_id) in control["dismissed"]
                    or event["github_id"] in control["dismissed"] or event["github_id"] in deleted):
                raise BranchRefused("A review input was removed, dismissed, or is no longer from the project team.")
        return fresh

    def deliver(self, item, action, tree, *, approved=None, override=False):
        fresh = self._authorize(item, action, approved=approved)
        action_id = action["id"]
        folder = self.folder(action_id)
        end = action["prepared_sha"]
        try:
            saved = json.loads((folder / "output" / "checked.json").read_text())
            changes, patch = tree.diff(end)
            merged_base = tree.merge_parent(end)
            if action["kind"] == "CHAT":
                parent_matches = merged_base is None and tree.first_parent(end) == action["start_sha"]
            else:
                parent_matches = merged_base is None or tree.first_parent(end) == item["head_sha"]
            paths, counted = _own_changes(tree, changes, merged_base, end=end, conflicts=set(saved.get("conflicts", ())))
            checked_patch = (folder / "diff.patch").read_bytes()
        except (OSError, ValueError, GitError):
            raise BranchRefused("The checked commit or its recorded validation is unavailable.") from None
        if not parent_matches or patch != checked_patch or decide.protected_paths(paths, fresh):
            raise BranchRefused("The prepared change no longer matches the checked, unprotected diff.")
        if (saved["check_command"], saved["check_network"]) != (fresh["check_command"], fresh["check_network"]):
            raise BranchRefused("The source check command changed. Request a new action to run the current checks.")
        if action["kind"] != "CHAT" and not override:
            rule = decide.diff_rule(counted, set(saved["allowed"]), max_files=fresh["max_files"], max_lines=fresh["max_lines"])
            if rule:
                raise BranchRefused(rule)
        if self.credential_block(item, action_id, tree.credential_diff(end, paths=paths if merged_base else None),
                                 prepared=True):
            if approved:
                self._close(approved)
            return
        summary = action["summary"]
        # Keep the commit and reply queue durable before attempting the push.
        self.conn.execute("UPDATE agent_action SET result = NULL, ended_at = NULL, step = 'Pushing' WHERE id = ?", (action_id,))
        with self.read_client(action_id) as gh:
            try:
                tree.push(self.conn, gh, action_id, action["start_sha"], action["prepared_sha"],
                          authorize=lambda: self._authorize(item, action, approved=approved),
                          approval_id=approved["id"] if approved else None)
            except (GitError, GitHubError, ValueError, OSError):
                if approved:
                    self.finish(action_id, action["result"], summary)
                raise
            if action["kind"] == "CHAT":
                self.pushed(action, action["prepared_sha"])
                try:
                    self._reread(item, gh, action["prepared_sha"])
                except (GitHubError, GitError, ValueError, OSError) as exc:
                    self.note(action_id, f"PR refresh pending: {exc}")
                return
            self.pushed(action, action["prepared_sha"], posting=True)
            if approved:
                self._close(approved)
            try:
                pr = self._reread(item, gh, action["prepared_sha"])
                try:
                    self.post_replies(item, action, gh, expected_head=action["prepared_sha"], pr=pr)
                finally:
                    self.rerequest_review(item, action, pr)
            except (GitHubError, PostError, GitError, ValueError, OSError) as exc:
                self.note(action_id, f"Follow-up pending: {exc}")
            finally:
                self.conn.execute("UPDATE agent_action SET result = 'PUSHED', ended_at = ? WHERE id = ?",
                                  (work.stamp(), action_id))

    def pushed(self, action, sha, *, posting=False):
        with transaction(self.conn):
            self.conn.execute("UPDATE agent_action SET pushed_sha = ?, result = ?, ended_at = ?, step = ? WHERE id = ?",
                              (sha, None if posting else "PUSHED", None if posting else work.stamp(),
                               "Posting replies" if posting else action["step"], action["id"]))
            work.mark_handled(self.conn, action["id"], json.loads(action["answers_event_ids"]))
            if action["kind"] == "CHAT":
                self.chat_reply(action, self.checked_chat_reply(action["id"]) or action["summary"], update=True)
                self.conn.execute("""
                    UPDATE escalation SET state = 'ANSWERED', closed_at = ?
                    WHERE action_id = ? AND kind = 'APPROVE_PUSH' AND state = 'OPEN'
                """, (work.stamp(), action["id"]))
        self.note(action["id"], f"PUSHED {sha}")

    def _reread(self, item, gh, expected_head):
        pr = gh.json(f"/repos/{item['repository']}/pulls/{item['number']}")
        if (pr.get("head") or {}).get("sha") != expected_head:
            raise HeadMoved("GitHub reports a different head; replies are pending a fresh poll.")
        owners, _ = work.owner_logins(self.conn, item["project_id"])
        if (pr.get("state") != "open" or login(pr.get("user")) not in owners
                or not decide.pull_repository(pr, item["repository"])
                or (pr.get("head") or {}).get("ref") != item["head"]):
            raise BranchRefused("GitHub did not confirm the owner PR for the reply.")
        if expected_head != item["head_sha"]:
            status = _merge_status(pr)
            details = json.loads(item["details"])
            details.update(merge_status=status, raw_merge_status=pr.get("mergeable_state"), merge_version=None,
                           approved_head=False, approved_at="", ci_unread=False)
            self.conn.execute("UPDATE work_item SET head_sha = ?, merge_state = ?, checks_state = 'PENDING', details = ? "
                              "WHERE id = ? AND head_sha = ?", (expected_head, state.merge_state(status), json.dumps(details),
                                                               item["id"], item["head_sha"]))
        return pr

    def rerequest_review(self, item, action, pr):
        if action["kind"] != "APPLY_INPUT":
            return
        fresh = work.agent_item(self.conn, item["id"])
        if not fresh or not fresh["rerequest_review"]:
            return
        owners, _ = work.owner_logins(self.conn, item["project_id"])
        if (pr.get("state") != "open" or login(pr.get("user")) not in owners
                or not decide.pull_repository(pr, fresh["repository"])
                or (pr.get("head") or {}).get("ref") != fresh["head"]):
            return
        path = f"/repos/{fresh['repository']}/pulls/{fresh['number']}/requested_reviewers"
        if self.conn.execute("""
            SELECT 1 FROM work_request WHERE action_id = ? AND method = 'POST' AND path = ?
        """, (action["id"], path)).fetchone():
            return
        requested = {login(user) for user in pr.get("requested_reviewers") or ()}
        actors = self.conn.execute("""
            SELECT DISTINCT actor_raw FROM work_event WHERE work_item_id = ?
              AND id IN (SELECT value FROM json_each(?))
        """, (item["id"], action["answers_event_ids"]))
        logins = {row[0].strip().lower().removeprefix("@") for row in actors}
        reviewers = sorted({actor for actor in logins if actor and not actor.endswith("[bot]")} - owners - requested)
        if not reviewers:
            return
        try:
            writer = GitHubWriter(self.conn, self.config.data_dir, transport=self.transport)
            writer.request_review(action["id"], item["id"], reviewers)
        except (PostError, WriteRefused, OSError) as exc:
            message = f"Could not ask reviewers again: {exc}"
            self.note(action["id"], message)
            self.conn.execute("UPDATE agent_action SET summary = trim(summary || ' ' || ?) WHERE id = ?",
                              (_safe_text(message), action["id"]))

    def post_replies(self, item, action, gh, *, expected_head, pr=None):
        action_id = action["id"]
        if pr is None:
            self._reread(item, gh, expected_head)
        writer = GitHubWriter(self.conn, self.config.data_dir, transport=self.transport)
        rows = self.conn.execute("SELECT * FROM work_reply WHERE action_id = ? AND sent_url IS NULL ORDER BY id",
                                 (action_id,)).fetchall()
        events = {e["id"]: e for e in work.agent_events(self.conn, item)}
        for row in rows:
            event = events.get(row["event_id"])
            try:
                url = self.post_reply(item, action, gh, writer, row, event)
            except (GitHubNotFound, BranchRefused):
                if not action["prepared_sha"] and action["result"] != "NO_CHANGE":
                    raise
                self.note(action_id, "A reply target is no longer available.")
                url = ""
            with transaction(self.conn):
                self.conn.execute("UPDATE work_reply SET sent_url = ? WHERE id = ?", (url, row["id"]))
                urls = [r[0] for r in self.conn.execute("SELECT sent_url FROM work_reply WHERE action_id = ? AND sent_url <> '' "
                                                       "ORDER BY id", (action_id,))]
                self.conn.execute("UPDATE agent_action SET reply_urls = ? WHERE id = ?", (json.dumps(urls), action_id))
                if event:
                    work.mark_handled(self.conn, action_id, [event["id"]])

    def post_reply(self, item, action, gh, writer, row, event):
        if row["event_id"] is not None and (not event or not event["trusted"]):
            raise BranchRefused("The reply input is no longer from the project team.")
        comment_id = int(event["github_id"].split(":")[1]) if event and event["kind"] == "REVIEW_COMMENT" else None
        prefix = f"/repos/{item['repository']}"
        if comment_id:
            remote = gh.json(f"{prefix}/pulls/comments/{comment_id}")
            if remote.get("pull_request_url") != f"https://api.github.com{prefix}/pulls/{item['number']}":
                raise BranchRefused("GitHub did not confirm the review comment's pull request.")
            comment_id = remote.get("in_reply_to_id") or comment_id
        if row["attempted"]:
            group = "pulls" if comment_id else "issues"
            previous = gh.paged(f"{prefix}/{group}/{item['number']}/comments", max_pages=None)
            for comment in previous:
                if comment.get("body") == row["body"] and (not comment_id or comment.get("in_reply_to_id") == comment_id):
                    return comment.get("html_url") or ""
        self._authorize(item, action, approved=action["answers_escalation_id"] or action["result"] == "NO_CHANGE",
                        pushed=bool(action["prepared_sha"]))
        if event and not any(e["id"] == event["id"] and e["trusted"] for e in work.agent_events(self.conn, item)):
            raise BranchRefused("The reply input is no longer from the project team.")
        self.conn.execute("UPDATE work_reply SET attempted = 1 WHERE id = ?", (row["id"],))
        if comment_id:
            response = writer.reply(action["id"], item["id"], comment_id, row["body"], reader=gh)
        else:
            response = writer.comment(action["id"], item["id"], row["body"])
        return response.get("html_url") or ""

    def retry_replies(self, item, action):
        if action["result"] == "PUSHED":
            self.conn.execute("""
                UPDATE agent_action SET result = NULL, ended_at = NULL, step = 'Posting replies' WHERE id = ?
            """, (action["id"],))
        try:
            with self.read_client(action["id"]) as gh:
                # Replies can still be posted if the owner adds a later commit to the same PR.
                self.post_replies(item, action, gh, expected_head=item["head_sha"])
        except (GitHubNotFound, BranchRefused):
            self.note(action["id"], "Reply target is no longer available.")
            self.conn.execute("UPDATE work_reply SET sent_url = '' WHERE action_id = ? AND sent_url IS NULL", (action["id"],))
        except (GitHubError, PostError, GitError, OSError, ValueError) as exc:
            self.note(action["id"], f"Reply retry pending: {exc}")
        finally:
            if action["result"] == "PUSHED":
                self.conn.execute("UPDATE agent_action SET result = 'PUSHED', ended_at = ? WHERE id = ?",
                                  (action["ended_at"], action["id"]))

    def prune(self):
        retention.prune_action_artifacts(self.conn, self.config.data_dir / "actions", self.now,
                                         int(work.setting(self.conn, "work_days", str(retention.WORK_DAYS))))
        cutoff = work.stamp(self.now - timedelta(days=7))
        for row in self.conn.execute("""
            SELECT w.*, s.key AS source_key, s.github_repo AS repository
            FROM work_item w JOIN source s ON s.id = w.source_id
            WHERE w.kind = 'PR' AND w.github_state IN ('MERGED', 'CLOSED') AND w.changed_at < ? AND s.github_repo <> ''
        """, (cutoff,)):
            self.tree_factory(self.config, dict(row), deadline=self.deadline).remove()
            for action in self.conn.execute("""
                SELECT id FROM agent_action WHERE work_item_id = ? AND kind = 'CHAT'
            """, (row["id"],)):
                self._action_tree(dict(row), action["id"], "CHAT", deadline=self.deadline).remove()


class Attempt:
    def __init__(self, tick, action_id, item, events, kind, *, selection=None):
        self.tick, self.id, self.item, self.events, self.kind = tick, action_id, item, events, kind
        self.folder = tick.folder(action_id)
        seconds = int(work.setting(tick.conn, "agent_action_timeout_s"))
        self.tree = tick._action_tree(item, action_id, kind, deadline=min(tick.deadline, time.monotonic() + seconds))
        self.conflicts = set()
        self.merge_entries = set()
        self.input_urls = [event["url"] for event in events]
        self.selection = selection or work.agent_model(tick.conn)

    def can_retry(self, remaining):
        return self.selection["provider"] == "codex" or remaining >= 0.01

    def run(self, payload, owner_text, answer, *, message=None):
        self.tree.prepare()
        self.allowed = set() if self.kind == "CHAT" else self.tree.pr_files() | {e["path"] for e in self.events if e["path"]}
        if self.kind == "RESOLVE_CONFLICT":
            self.tick.step(self.id, "Merging main")
            self.conflicts, history = self.tree.merge()
            if protected := decide.protected_paths(self.conflicts, self.item):
                self.escalate("RULE", "Protected paths have conflicts: " + ", ".join(protected), "R-W6 case 2")
                return
            self.merge_entries = self.tree.merge_entries()
            self.allowed.update(self.conflicts)
            inputs = conflict.inputs(self.tree, payload["pr"], self.conflicts, history)
            if self.events:
                inputs["events"] = review.event_inputs(payload, self.events)
        elif self.kind == "APPLY_INPUT":
            inputs = review.inputs(self.tree, payload, self.events)
        elif self.kind == "CHAT":
            inputs = chat.inputs(self.tree, payload, self.tick.conn, self.item, message, owner_text, self.id)
        else:
            with self.tick.read_client(self.id) as gh:
                inputs = checks.inputs(self.tree, gh, self.item["repository"])
            self.input_urls.extend(check["url"] for check in inputs["checks"] if check["url"])
        if self.kind != "CHAT":
            if owner_text:
                inputs["owner_answer"] = owner_text
            inputs["allowed_files"] = sorted(self.allowed)
        cost = self.tick.budget()
        for attempt in (1, 2):
            result = self.model(inputs, attempt, cost)
            if result is None:
                return
            report, charged = result
            cost = queue.cents(cost - charged)
            try:
                self.validate(report, answer)
            except RetryCheck as exc:
                if attempt == 1 and self.can_retry(min(cost, self.tick.budget())):
                    inputs["retry"] = str(exc)
                    cost = min(cost, self.tick.budget())
                    continue
                if exc.check == "markers" and self.kind != "CHAT":
                    self.escalate("UNSURE", str(exc), "R-W6 case 1")
                else:
                    self.fail_checks(str(exc))
            return

    def model(self, inputs, attempt, budget):
        number = str(attempt)
        inputs = json.loads(_safe_text(json.dumps(inputs)))
        _json_file(self.folder / "input" / f"{number}.json", inputs)
        name = self.selection["model"] or ("Codex" if self.selection["provider"] == "codex" else "Claude")
        attempts = 1 if self.kind == "PLAN_ISSUE" else 2
        self.tick.step(self.id, f"Asking {name} (attempt {attempt} of {attempts})")
        provider = self.selection["provider"]
        options = (dict(provider=provider, model_name=self.selection["model"],
                        effort=self.selection["effort"]) if self.tick.model is None else {})
        timeout = self.tree.seconds_left()
        self.tick.conn.execute("UPDATE agent_action SET model_asked = 1 WHERE id = ?", (self.id,))
        label = f"Attempt {attempt} of {attempts}"
        with activity.Writer(self.tick.config.db_path, self.id) as feed:
            configured_model = self.selection["model"] or "CLI default"
            feed.add("ATTEMPT", f"{label} · {provider} · {configured_model} · {self.selection['effort']}")
            if self.tick.model is None:
                options["on_event"] = feed.add
            result = self.model_call(inputs, config=self.tick.config, cwd=self.tree.path,
                                     timeout=timeout, budget_usd=budget, **options)
            if result.provider != provider:
                feed.add("ATTEMPT", f"{label} · {result.provider} · Provider switch")
            if result.error:
                feed.add("ERROR", result.error)
        cost = result.cost if result.provider == "claude" and math.isfinite(result.cost) and result.cost >= 0 else 0
        model = self.selection["model"] if result.provider == self.selection["provider"] else ""
        self.tick.conn.execute("""
            UPDATE agent_action SET provider = ?, model = ?, model_cost = model_cost + ?,
              model_seconds = model_seconds + ? WHERE id = ?
        """, (result.provider, model, cost, result.seconds, self.id))
        if result.limited or (self.selection["provider"] == "claude" and cost > budget + 1e-8):
            label = "Codex" if result.provider == "codex" else "Claude"
            reason = (f"{label} reported a usage limit." if result.limited
                      else f"{label} used the action's remaining budget.")
            if self.kind == "CHAT":
                self.tick.finish(self.id, "FAILED", reason)
            else:
                self.escalate("LIMIT", reason, "R-W6 case 9")
            return None
        if result.data is None and result.error and result.error != "the answer did not match the output form":
            self.tick.finish(self.id, "FAILED", result.error)
            if self.kind in ("FIX_CHECKS", "WORK_ISSUE") and self.tick.attempts(self.item, self.kind) >= self.tick.attempt_limit():
                self.tick.escalate(self.item, self.id, "CHECKS", "The attempts did not fix the checks.", rule="R-W8")
            return None
        self.tree.seconds_left()
        data = json.loads(_safe_text(json.dumps(result.data)))
        _json_file(self.folder / "output" / f"{number}.json", data)
        return editor.parse(data), cost

    def model_call(self, inputs, **kwargs):
        if self.tick.model is None:
            kwargs["pr_action"] = True
        return ACTION_MODULE[self.kind].act(self.tick.model, inputs, **kwargs)

    def escalate(self, kind, reason, rule="", **options):
        context = {"event_ids": [e["id"] for e in self.events], "input_urls": [e["url"] for e in self.events]}
        context.update(options.pop("context", {}))
        with transaction(self.tick.conn) if self.kind == "CHAT" else nullcontext():
            self.tick.finish(self.id, "ESCALATED", reason)
            self.tick.escalate(self.item, self.id, kind, reason, rule=rule, context=context, **options)

    def fail_checks(self, reason):
        self.tick.finish(self.id, "FAILED", reason, check_result="FAILED")
        if self.kind != "CHAT" and self.tick.attempts(self.item, self.kind) >= self.tick.attempt_limit():
            self.tick.escalate(self.item, self.id, "CHECKS", "The source check command still fails.",
                               rule="R-W8", prepared=str(self.folder / "check.log"))

    def _own_worktree_paths(self, paths, merged_base):
        return _own_paths(paths, self.tree.changed_paths(merged_base), self.conflicts) if merged_base else paths

    def validate(self, report, answer):
        self.tick.step(self.id, "Checking the result")
        if self.kind == "CHAT":
            if (report is None or report.plan is not None or report.outcome == "UNSURE"
                    or report.inputs or report.conflicts):
                self.tick.finish(self.id, "FAILED", "The model report did not match the chat action form.")
                return
            if report.outcome == "NO_CHANGE":
                if self.tree.changed_paths() or self.tree.head() != self.item["head_sha"] or self.tree.merge_parent():
                    self.tick.finish(self.id, "FAILED", "The model reported no change, but the work tree changed.")
                else:
                    self.tick.finish(self.id, "NO_CHANGE", report.summary, chat_body=report.reply.strip())
                return
        if report is None or report.plan is not None:
            self.escalate("UNSURE", "The model report did not match the PR action form.", "R-W6 case 1")
            return
        if self.kind not in ACTION_MODULE and self.has_doubt(report):
            doubt = report.doubts[0] if report.doubts else None
            self.escalate("UNSURE", doubt.about if doubt else "The model reported doubt about this action.", "R-W6 case 1",
                          choices=doubt.options if doubt else (), recommended=doubt.recommended if doubt else 0)
            return
        expected = {str(e["id"]) for e in self.events}
        if (sorted(part.event for part in report.inputs) != sorted(expected)
                or sorted(part.path for part in report.conflicts) != sorted(self.conflicts)):
            self.escalate("UNSURE", "The report does not account for every input and conflict exactly once.", "R-W6 case 1")
            return
        paths = self.tree.changed_paths() | self.conflicts
        if markers := self.tree.markers(paths):
            raise RetryCheck("markers", "Conflict markers remain in: " + ", ".join(markers))
        merged_base = self.tree.merge_parent()
        if self.kind == "CHAT" and merged_base:
            self.tick.finish(self.id, "FAILED", "The chat action attempted to merge into the PR head.")
            return
        own = self._own_worktree_paths(paths, merged_base)
        staged = self.tree.staged_paths()
        # A secret-like name that only came from the merged base is already on the base branch.
        if (any(_is_input_path(path) for path in staged)
                or any(SECRET_NAME.search(Path(path).name) for path in staged & own)):
            self.tick.finish(self.id, "FAILED", "An input or secret-pattern path is staged.", check_result="FAILED")
            return
        if protected := decide.protected_paths(own, self.item):
            self.escalate("RULE", "Changed protected paths: " + ", ".join(protected), "R-W6 case 2")
            return
        self.tree.stage()
        if self.tree.conflicts():
            raise RetryCheck("markers", "The index contains unresolved conflict entries.")
        changes, patch = self.tree.diff()
        paths, counted = _own_changes(self.tree, changes, merged_base, conflicts=self.conflicts)
        allowed = self.allowed | self.tree.unmodified_merge_paths(self.merge_entries)
        rule = (decide.diff_rule(counted, allowed, max_files=self.item["max_files"], max_lines=self.item["max_lines"])
                if self.kind != "CHAT" else "")
        if self.tick.credential_block(self.item, self.id, self.tree.credential_diff(paths=paths if merged_base else None)):
            return
        self._record_diff(counted, patch)
        if (any(_is_input_path(path) for path in changes)
                or any(SECRET_NAME.search(Path(path).name) for path in counted)):
            self.tick.finish(self.id, "FAILED", "An input or secret-pattern path is staged.", check_result="FAILED")
            return
        if rule:
            _json_file(self.folder / "output" / "override.json",
                       dict(allowed=sorted(allowed), conflicts=sorted(self.conflicts), report=report.model_dump(),
                            input_urls=self.input_urls))
            self.escalate("RULE", rule, "R-W6 case 3", choices=["Do it this way: …", "Go ahead"],
                          prepared=str(self.folder / "diff.patch"))
            return
        if self.run_checks(patch):
            self.complete(report, changes, allowed, answer)

    def run_checks(self, patch):
        self.tick.step(self.id, "Running checks")
        ok, log, network_note = checks.check(self.tree, self.item)
        with (self.folder / "check.log").open("ab") as stream:
            stream.write(log)
        if network_note:
            self.tick.note(self.id, network_note)
        self.tick.conn.execute("UPDATE agent_action SET check_result = ? WHERE id = ?",
                               (("PASSED" if ok else "FAILED") + (f" ({network_note})" if network_note else ""), self.id))
        if not ok:
            raise RetryCheck("command", "The source check command failed. Log tail:\n" + log[-8000:].decode("utf-8", "replace"))
        self.tree.stage()
        if self.tree.head() != self.item["head_sha"] or self.tree.diff()[1] != patch:
            self.tick.finish(self.id, "FAILED", "The check command changed the candidate diff.", check_result="FAILED")
            return False
        return True

    def complete(self, report, changes, allowed, answer):
        if self.kind == "CHAT":
            if changes:
                self.prepare(report, allowed, answer)
            else:
                self.tick.finish(self.id, "FAILED", "The model reported a change but produced no diff.")
            return
        if self.review_questions(report):
            return
        if report.outcome == "NO_CHANGE" and changes and self.kind != "RESOLVE_CONFLICT":
            self.escalate("UNSURE", "The report says no change, but the work tree has a diff.", "R-W6 case 1")
            return
        doubtful = self.has_doubt(report)
        if not changes and not self.conflicts and self.kind == "FIX_CHECKS" and not doubtful:
            self.fail_checks("The model produced no change for the failing checks.")
            return
        if not changes and (not self.conflicts or doubtful):
            if report.outcome == "CHANGED" or any(part.how == "APPLIED" for part in report.inputs):
                self.escalate("UNSURE", "The model reported a change but produced no diff.", "R-W6 case 1")
            elif doubtful:
                self.ask_without_change(report)
            else:
                self.tick.finish(self.id, "NO_CHANGE", report.summary)
            return
        self.prepare(report, allowed, answer)

    def confirm_rule(self, escalation):
        data = json.loads((self.folder / "output" / "override.json").read_text())
        report = editor.parse(data["report"])
        self.conflicts = set(data["conflicts"])
        self.input_urls = data["input_urls"]
        if self.tree.remote_head() != self.item["head_sha"]:
            raise HeadMoved("The remote PR head moved before approval.")
        paths = self.tree.changed_paths()
        merged_base = self.tree.merge_parent()
        if (not report or self.tree.conflicts() or self.tree.markers(paths)
                or decide.protected_paths(self._own_worktree_paths(paths, merged_base), self.item)
                or any(_is_input_path(path) for path in paths)):
            raise BranchRefused("The rule-stopped change no longer passes the mandatory checks.")
        self.tree.stage()
        changes, patch = self.tree.diff()
        if patch != (self.folder / "diff.patch").read_bytes():
            raise BranchRefused("The rule-stopped diff changed before approval.")
        paths, _ = _own_changes(self.tree, changes, merged_base, conflicts=self.conflicts)
        if (self.tick.credential_block(self.item, self.id, self.tree.credential_diff(paths=paths if merged_base else None))
                or not self.run_checks(patch) or self.review_questions(report)):
            self.tick._close(escalation)
            return
        if not changes or report.outcome == "NO_CHANGE":
            raise BranchRefused("The checked diff and the model's report disagree.")
        self.prepare(report, set(data["allowed"]), escalation, override=True)

    def _record_diff(self, changes, patch):
        (self.folder / "diff.patch").write_bytes(patch)
        self.tick.conn.execute("UPDATE agent_action SET files_changed = ?, lines_changed = ? WHERE id = ?",
                               (len(changes), sum(lines or 0 for lines in changes.values()), self.id))

    def review_questions(self, report):
        events = {str(e["id"]): e for e in self.events}
        questions = [part for part in report.inputs if part.how == "QUESTION"]
        if questions:
            for part in questions:
                event = events[part.event]
                if not part.draft_answer.strip():
                    self.escalate("UNSURE", "The model omitted a drafted answer to a review question.", "R-W6 case 1")
                    return True
                self.escalate("QUESTION", "A reviewer asked a question.", "R-W6 case 6",
                              context=dict(event_id=event["id"], event_ids=[event["id"]], url=event["url"],
                                           draft_answer=part.draft_answer), prepared=part.draft_answer)
            return True
        if any(part.how == "NOT_APPLICABLE" for part in report.inputs):
            self.escalate("RULE", "A review input was outside the action's scope or could not be applied.", "R-W6 case 6")
            return True
        return False

    def prepare(self, report, allowed, answer, *, override=False):
        action = self.tick._action_row(self.id)
        self.tick._authorize(self.item, action, approved=True)
        self.tree.seconds_left()
        urls = list(self.input_urls)
        if answer or self.kind != "APPLY_INPUT":
            urls.append(self.item["url"])
        sha = self.tree.commit(self.id, report.summary, urls)
        if self.tree.diff(sha)[1] != (self.folder / "diff.patch").read_bytes():
            raise GitError("The commit differs from the checked diff.")
        checked = dict(allowed=sorted(allowed), check_command=self.item["check_command"], check_network=self.item["check_network"])
        if self.conflicts:
            checked["conflicts"] = sorted(self.conflicts)
        if self.kind == "CHAT":
            checked["reply"] = report.reply.strip() or report.summary
        _json_file(self.folder / "output" / "checked.json", checked)
        with transaction(self.tick.conn):
            self.tick.conn.execute("UPDATE agent_action SET prepared_sha = ?, summary = ? WHERE id = ?",
                                   (sha, report.summary, self.id))
            if self.kind != "CHAT":
                self.queue_replies(report, sha)
        patch = str(self.folder / "diff.patch")
        if override:
            self.tick.deliver(self.item, self.tick._action_row(self.id), self.tree, approved=answer, override=True)
        elif write_item(self.tick.conn, self.item["id"])["mode"] == "ASK":
            self.tick.step(self.id, "Waiting for your approval")
            action = self.tick._action_row(self.id)
            stat = f"{action['files_changed']} files, {action['lines_changed']} changed lines"
            body = None
            if self.kind == "CHAT":
                waiting = "\n\nThe change is waiting for approval on the card above."
                body = checked["reply"][:work.CHAT_MAX_LENGTH - len(waiting)] + waiting
            with transaction(self.tick.conn) if self.kind == "CHAT" else nullcontext():
                self.tick.finish(self.id, "PREPARED", report.summary, chat_body=body)
                self.tick.escalate(self.item, self.id, "APPROVE_PUSH", f"Push the checked commit? {stat}.",
                                   context={"diff_stat": stat}, prepared=patch)
        else:
            self.tick.deliver(self.item, self.tick._action_row(self.id), self.tree)

    def queue_replies(self, report, sha):
        link = f"https://github.com/{self.item['repository']}/commit/{sha}"
        if self.kind == "RESOLVE_CONFLICT":
            files = ", ".join(sorted(self.conflicts))
            message = f"Merged `{self.item['base']}`."
            if files:
                message = f"Merged `{self.item['base']}` and resolved conflicts in {files}."
            self.tick.queue_reply(self.id, None, f"{message} {link}")
        for part in report.inputs:
            if part.how == "APPLIED":
                self.tick.queue_reply(self.id, int(part.event), f"{part.reply.strip() or 'applied in'} {link}")
        if self.has_doubt(report):
            self.queue_doubts(report, link=link)

    @staticmethod
    def has_doubt(report):
        return report.outcome == "UNSURE" or bool(report.doubts) or any(part.how == "UNSURE" for part in report.inputs)

    def ask_without_change(self, report):
        tick = self.tick
        tick._authorize(self.item, tick._action_row(self.id), approved=True)
        with transaction(tick.conn):
            about = self.queue_doubts(report)
            work.mark_handled(tick.conn, self.id, [event["id"] for event in self.events])
            tick.step(self.id, "Posting replies")
            tick.finish(self.id, "NO_CHANGE", f"Asked on the PR: {about}")
        tick.retry_replies(self.item, tick._action_row(self.id))

    def queue_doubts(self, report, *, link=""):
        tick = self.tick
        subjects = []
        unchanged = "I have not changed anything yet."
        input_prefix, option_prefix = work.PR_DOUBT_PREFIXES
        for part in report.inputs:
            if part.how != "UNSURE":
                continue
            subject = part.doubt.strip() or part.reply.strip() or "how to apply this input"
            subjects.append(subject)
            body = (f"{input_prefix} {subject}. {link}." if link
                    else f"{option_prefix} {subject}. {unchanged}")
            tick.queue_reply(self.id, int(part.event), f"{body} Reply here if it should be different.")
        for doubt in report.doubts:
            subjects.append(doubt.about)
            chosen = doubt.options[doubt.recommended]
            others = ", ".join(option for i, option in enumerate(doubt.options) if i != doubt.recommended)
            decision = f'I went with "{chosen}".' if link else f'{unchanged} My recommendation is "{chosen}".'
            options = f" Other options: {others}." if others else ""
            commit = f" {link}." if link else ""
            follow_up = "Reply here if one of the others is right." if others else "Reply here if it should be different."
            tick.queue_reply(self.id, None, f"{option_prefix} {doubt.about}. {decision}{options}{commit} {follow_up}")
        if not subjects:
            subjects.append(report.summary)
            status = f"I made my best attempt. {link}." if link else unchanged
            tick.queue_reply(self.id, None, f"{option_prefix} {report.summary}. {status} Reply here with your guidance.")
        return report.doubts[0].about if report.doubts else subjects[0]


class RetryCheck(Exception):
    def __init__(self, check, message):
        super().__init__(message)
        self.check = check


def run_tick(conn, config, tick_id, *, now, observed, github_factory, model=None, transport=None, tree_factory=WorkTree,
             part="PULLS", cycle=None, service=False, before_action=None, prune=None):
    if prune is None:
        prune = not service
    try:
        with exclusive(config.data_dir / "work.lock", "work tick"):
            tick = WorkTick(conn, config, tick_id, now, github_factory, model=model, transport=transport,
                            tree_factory=tree_factory, cycle=cycle)
            can_write = write_token_available(config.data_dir)
            if can_write:
                if part == "ISSUES":
                    from .actions import issue

                    issue.run(tick, observed)
                else:
                    tick.run(observed, before_action=before_action)
            if part == "PULLS" and not can_write:
                for item, _ in tick.observed_items(observed):
                    work.refresh_pr_turn(conn, item, at=tick.at, mode="OFF")
            if part == "PULLS" and prune:
                tick.prune()
    except Busy:
        return "A work tick is in progress."
    except (GitError, GitHubError, OSError, ValueError, sqlite3.Error) as exc:
        return f"Work tick could not finish: {_safe_text(exc)}"
    return ""
