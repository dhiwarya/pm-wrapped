"""Work-table writes and reads for My work (Design §4 and §5-7)."""

from __future__ import annotations

import json
import stat
from collections import defaultdict
from datetime import UTC, date, datetime
from urllib.parse import quote

from ..adapters import object_list
from ..adapters.github import merge_observation
from ..adapters.links import endpoints, identity, item_url
from ..sources.github import login, owner_issue, owner_pull, review_owed
from ..work import state
from .db import transaction

INPUT_FIELDS = {"reviews": "REVIEW", "review_comments": "REVIEW_COMMENT", "comments": "COMMENT"}
PR_DOUBT_PREFIXES = ("PMD agent: I applied this as follows, but I'm not sure:", "PMD agent: I wasn't sure about")
ITEM_FIELDS = ("source_id", "kind", "number", "title", "url", "author_raw", "github_state", "draft", "base", "head",
               "head_sha", "merge_state", "checks_state", "review_state", "state", "turn", "turn_person_id", "checked_at", "details")
WORK_WRITES = {"upsert_item", "insert_events", "replace_links", "log_request", "update_item", "mark_handled",
               "refresh_pr_turn", "refresh_issue_turn"}
INSTRUCTION_CHOICES = {"do it this way", "change it", "try again with", "change the plan", "raise today's limit to"}
TEXT_CHOICES = {"PLAN": "change the plan", "CLOSE": "post it", "QUESTION": "send", "APPROVE_PUSH": "change it",
                "CHECKS": "try again with", "LIMIT": "raise today's limit to"}


def escalation_options(row):
    return [option if isinstance(option, str) else option.get("label") or option.get("text") or option.get("choice")
            for option in json.loads(row["options"])]


def answer_choice(kind, choice):
    if choice == "TEXT":
        return TEXT_CHOICES.get(kind, "do it this way")
    return choice.partition(":")[0].strip(" .…").lower().replace("’", "'").replace("_", " ")


def dismissible_input(item, event, control):
    details = item["details"] if isinstance(item["details"], dict) else json.loads(item["details"])
    return (event["kind"] in INPUT_FIELDS.values() and not event["handled_by_action_id"]
            and bool(event["body"].strip()) and str(event["id"]) not in control["dismissed"]
            and event["github_id"] not in control["dismissed"]
            and event["github_id"] not in details.get("deleted_inputs", ()))


def token_version(info):
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def write_token_status(data_dir):
    try:
        info = (data_dir / "secrets" / "github-write-token").lstat()
    except OSError:
        return "Missing"
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or not info.st_size:
        return "Missing"
    try:
        record = json.loads((data_dir / "github-write-expiry.json").read_text())
        if record["version"] == token_version(info):
            return f"Present · expires {date.fromisoformat(record['expires'])}"
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return "Present"


def owner_person_id(conn, project_id=None):
    row = conn.execute("""
        SELECT id FROM person WHERE id = coalesce(
            (SELECT owner_person_id FROM project WHERE id = ?),
            (SELECT value FROM setting WHERE key = 'owner_person_id'))
    """, (project_id,)).fetchone()
    return row[0] if row else None


def owner_logins(conn, project_id=None):
    if project_id is None:
        people = conn.execute("""
            SELECT DISTINCT coalesce(owner_person_id, (SELECT id FROM person WHERE id =
                (SELECT value FROM setting WHERE key = 'owner_person_id')))
            FROM project WHERE state = 'ACTIVE'
        """)
        ids = [row[0] for row in people if row[0] is not None]
    else:
        person_id = owner_person_id(conn, project_id)
        ids = [person_id] if person_id is not None else []
    if not ids:
        return set(), "Choose who My work tracks in Settings → Project → Overview."
    aliases = conn.execute("""
        SELECT value FROM person_alias WHERE kind = 'GITHUB' AND person_id IN (SELECT value FROM json_each(?))
    """, (json.dumps(ids),))
    names = {name for row in aliases if (name := row[0].strip().lower().removeprefix("@"))}
    if names:
        return names, ""
    people = conn.execute("""
        SELECT display_name FROM person WHERE id IN (SELECT value FROM json_each(?))
        ORDER BY display_name COLLATE NOCASE
    """, (json.dumps(ids),))
    label = ", ".join(row[0] for row in people)
    return names, f"Add a GitHub username for {label} in Settings → Project → Team."


def _scope_reason(conn, project_key):
    project = conn.execute("SELECT id FROM project WHERE key = ?", (project_key,)).fetchone()
    return owner_logins(conn, project[0] if project else None)[1]


def _event_ids(escalation):
    context = json.loads(escalation["context"])
    return {str(value) for value in [context.get("event_id"), *context.get("event_ids", ()),
                                    *json.loads(escalation.get("answers_event_ids") or "[]")] if value is not None}


def _open_escalations(conn, item_id):
    return [dict(row) for row in conn.execute(
        "SELECT e.*, a.start_sha, a.kind AS action_kind, a.answers_event_ids, ea.at AS answered_at FROM escalation e "
        "LEFT JOIN agent_action a ON a.id = e.action_id LEFT JOIN escalation_answer ea ON ea.escalation_id = e.id "
        "WHERE e.work_item_id = ? AND e.state = 'OPEN' ORDER BY e.id",
        (item_id,),
    )]


def poll_records(conn, source_id, owners):
    records = {"PULLS": {}, "ISSUES": {}}
    if not owners:
        return records
    for row in conn.execute("SELECT * FROM work_item WHERE source_id = ? AND github_state = 'OPEN' ORDER BY kind", (source_id,)):
        if not _belongs(row, owners) or not json.loads(row["details"]).get("active"):
            continue
        fields = {"REVIEW_COMMENT": "review_comments", "COMMENT": "comments"}
        event_ids = set().union(*(_event_ids(e) for e in _open_escalations(conn, row["id"])))
        verify = []
        if event_ids:
            for event in _events(conn, row["id"]):
                if str(event["id"]) not in event_ids and event["github_id"] not in event_ids:
                    continue
                field, _, number = event["github_id"].partition(":")
                if field == fields.get(event["kind"]) and number.isdecimal():
                    verify.append((field, number))
        part = "ISSUES" if row["kind"] == "ISSUE" else "PULLS"
        records[part].setdefault(row["number"], {"checked_at": row["checked_at"], "verify_comments": verify})
    return records


def upsert_item(conn, item):
    fields = ", ".join(ITEM_FIELDS)
    values = [item[field] for field in ITEM_FIELDS]
    updates = ", ".join(f"{field} = excluded.{field}" for field in ITEM_FIELDS[3:])
    return conn.execute(
        f"INSERT INTO work_item ({fields}, first_seen_at, changed_at) "
        f"VALUES ({', '.join('?' for _ in values)}, ?, ?) "
        f"ON CONFLICT(source_id, kind, number) DO UPDATE SET {updates}, "
        "changed_at = CASE WHEN work_item.state <> excluded.state THEN excluded.changed_at ELSE work_item.changed_at END "
        "RETURNING id", (*values, item["checked_at"], item["changed_at"]),
    ).fetchone()[0]


def insert_events(conn, item_id, events):
    conn.executemany(
        "INSERT INTO work_event(work_item_id, github_id, kind, actor_raw, actor_person_id, trusted, body, path, line, at, url) "
        "VALUES (:work_item_id, :github_id, :kind, :actor_raw, :actor_person_id, :trusted, :body, :path, :line, :at, :url) "
        "ON CONFLICT(github_id) DO NOTHING", ({**event, "work_item_id": item_id} for event in events),
    )


def replace_links(conn, items, links, at, *, removed=()):
    """Refresh links incident to the checked items, keeping disappeared links as history."""
    affected = items.union(removed)
    if not affected:
        return
    wanted = {identity(row): row for row in links if items.intersection(endpoints(row))}
    with transaction(conn):
        for row in conn.execute("SELECT * FROM work_link WHERE gone_at IS NULL").fetchall():
            if not affected.intersection(endpoints(row)):
                continue
            current = wanted.pop(identity(row), None)
            if row["seen_at"] > at:
                continue
            if current is None:
                conn.execute("UPDATE work_link SET gone_at = ? WHERE id = ?", (at, row["id"]))
            else:
                updates = ", ".join(f"{key} = :{key}" for key in current)
                conn.execute(f"UPDATE work_link SET {updates}, seen_at = :seen_at WHERE id = :id",
                             dict(current, seen_at=at, id=row["id"]))
        for row in wanted.values():
            data = dict(row, seen_at=at)
            conn.execute(f"INSERT INTO work_link ({', '.join(data)}) VALUES ({', '.join(':' + key for key in data)})", data)


def stamp(moment=None):
    return (moment or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_request(conn, *, tick_id=None, action_id=None, method, host, path, status, at=None):
    conn.execute("INSERT INTO work_request(tick_id, action_id, method, host, path, status, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (tick_id, action_id, method, host, path, status, at or stamp()))


def _events(conn, item_id):
    return [dict(row) for row in conn.execute("SELECT * FROM work_event WHERE work_item_id = ? ORDER BY at, id", (item_id,))]


def _controls(conn, item):
    return [dict(row) for row in conn.execute(
        "SELECT * FROM work_control WHERE source_id = ? AND kind = ? AND number = ? ORDER BY at, id",
        (item["source_id"], item["kind"], item["number"]),
    )]


def _agent_mode(conn, source_id):
    row = conn.execute("SELECT mode FROM source_agent WHERE source_id = ?", (source_id,)).fetchone()
    return row[0] if row else "OFF"


def _team(conn, project_id):
    return {row["value"].strip().lower().removeprefix("@"): (row["person_id"], bool(row["team"])) for row in conn.execute(
        "SELECT a.*, pp.person_id AS team FROM person_alias a LEFT JOIN project_person pp "
        "ON pp.person_id = a.person_id AND pp.project_id = ? WHERE a.kind = 'GITHUB'", (project_id,),
    )}


class _TrustedLogins:
    def __init__(self, members=(), *, anyone=False):
        self.members = members
        self.anyone = anyone

    def __contains__(self, actor):
        actor = actor.strip().lower().removeprefix("@")
        return bool(actor) and (self.anyone or actor in self.members)


def trusted_logins(conn, project_id, source_id):
    row = conn.execute("SELECT input_from FROM source_agent WHERE source_id = ?", (source_id,)).fetchone()
    if row and row[0] == "ANYONE":
        return _TrustedLogins(anyone=True)
    owners, _ = owner_logins(conn, project_id)
    return _TrustedLogins(owners | {actor for actor, (_, trusted) in _team(conn, project_id).items() if trusted})


def agent_item(conn, item_id, *, include_off=False):
    row = conn.execute("""
        SELECT w.*, s.key AS source_key, s.github_repo AS repository, s.project_id, p.key AS project_key,
               coalesce(a.mode, 'OFF') AS mode, coalesce(a.input_from, 'TEAM') AS input_from,
               a.check_command, a.check_network, a.protected_paths, a.branch_prefix,
               coalesce(a.max_lines, 200) AS max_lines, coalesce(a.max_files, 10) AS max_files,
               coalesce(a.rerequest_review, 1) AS rerequest_review, coalesce(a.merge_approved, 0) AS merge_approved,
               coalesce(a.merge_method, 'SQUASH') AS merge_method, coalesce(a.delete_branch, 0) AS delete_branch,
               coalesce(a.merge_exclude_bases, '[]') AS merge_exclude_bases,
               coalesce(a.merge_wait_minutes, 10) AS merge_wait_minutes
        FROM work_item w JOIN source s ON s.id = w.source_id
        JOIN project p ON p.id = s.project_id LEFT JOIN source_agent a ON a.source_id = s.id
        WHERE w.id = ? AND w.github_state = 'OPEN' AND s.enabled AND p.state = 'ACTIVE'
          AND (? OR a.mode IN ('ASK', 'AUTO')) AND s.github_repo <> ''
    """, (item_id, include_off)).fetchone()
    return dict(row) if row else None


def setting(conn, key, default=None):
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def agent_service_age(conn, now):
    seen = setting(conn, "agent_service_seen_at")
    if seen:
        try:
            age = (now - datetime.fromisoformat(seen)).total_seconds()
        except (TypeError, ValueError):
            return None
        if age < 120:
            return max(0, int(age))
    return None


AGENT_MODEL_DEFAULTS = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}


def agent_model(conn):
    return {key: setting(conn, f"agent_{key}", value) for key, value in AGENT_MODEL_DEFAULTS.items()}


def agent_paused(conn):
    return setting(conn, "agent_paused", "0").lower() in ("1", "true", "on", "yes")


def agent_control(conn, item):
    return state.controls(_controls(conn, item), paused=agent_paused(conn))


CHAT_MAX_LENGTH = 20000


def chat_available(item, owners):
    return (item["kind"] == "PR" and item["mode"] in ("ASK", "AUTO")
            and item["author_raw"].lower() in owners and item["details"].get("active")
            and not item["details"].get("fork"))


def visible_chat(conn, source_key, number, project_key):
    items = _detail_items(conn, source_key, "PR", number, project_key)
    if len(items) != 1:
        return None
    item = items[0]
    return item if chat_available(dict(item, mode=item["agent_mode"]), owner_logins(conn, item["project_id"])[0]) else None


def add_chat_message(conn, item_id, role, body, *, action_id=None, at=None):
    return conn.execute("""
        INSERT INTO work_chat(work_item_id, role, body, action_id, at) VALUES (?, ?, ?, ?, ?) RETURNING id
    """, (item_id, role, body, action_id, stamp(at))).fetchone()[0]


def pending_chat(conn, item_id):
    # A reply may be inserted after several owner messages have been queued.
    return conn.execute("""
        SELECT * FROM work_chat WHERE work_item_id = ? AND role = 'OWNER' AND action_id IS NULL ORDER BY id LIMIT 1
    """, (item_id,)).fetchone()


def chat_messages(conn, item_id):
    return conn.execute("""
        SELECT m.*, a.pushed_sha FROM work_chat m LEFT JOIN agent_action a ON a.id = m.action_id
        WHERE m.work_item_id = ? ORDER BY m.id
    """, (item_id,))


def chat_step(conn, item_id):
    row = conn.execute("""
        SELECT a.step FROM agent_action a WHERE a.work_item_id = ? AND a.kind = 'CHAT' AND a.result IS NULL
        ORDER BY a.id DESC LIMIT 1
    """, (item_id,)).fetchone()
    return row["step"] if row else ""


def chat_approval_pending(conn, item_id):
    return conn.execute("""
        SELECT 1 FROM escalation e JOIN escalation_answer r ON r.escalation_id = e.id
        JOIN agent_action a ON a.id = e.action_id
        WHERE e.work_item_id = ? AND e.state = 'OPEN' AND e.kind = 'APPROVE_PUSH' AND a.kind = 'CHAT'
    """, (item_id,)).fetchone() is not None


def agent_events(conn, item):
    # Trust can change between polling and delivery. Use the current hand data.
    trusted = trusted_logins(conn, item["project_id"], item["source_id"])
    sent = {row[0] for row in conn.execute("""
        SELECT r.sent_url FROM work_reply r JOIN agent_action a ON a.id = r.action_id
        WHERE a.work_item_id = ? AND r.sent_url <> ''
    """, (item["id"],))}
    events = _events(conn, item["id"])
    questions = pr_doubt_replies(conn, item["id"]) if item["kind"] == "PR" else []
    threads = json.loads(item["details"]).get("review_comment_threads", {}) if questions else {}
    posted = {e["url"]: e["at"] for e in events if e["url"] in sent}
    owners = owner_logins(conn, item["project_id"])[0] if questions else ()
    for event in events:
        reply = event["url"] in sent
        answers = []
        if questions and not reply and not event["handled_by_action_id"] and event["kind"] in INPUT_FIELDS.values():
            field, _, comment_id = event["github_id"].partition(":")
            for question in questions:
                if event["at"] <= posted.get(question["sent_url"], question["started_at"]):
                    continue
                target = question["github_id"] or ""
                target_field, _, target_id = target.partition(":")
                same_thread = (field == target_field == "review_comments" and comment_id in threads
                               and threads[comment_id] == threads.get(target_id, target_id))
                # General PR comments are unthreaded. A comment can answer the latest open question
                # or cite the question's link directly.
                follows_comment = field == "comments" and target_field != "review_comments" and question["latest"]
                if same_thread or follows_comment or question["sent_url"] in event["body"]:
                    answers.append({"body": question["body"], "url": question["sent_url"]})
        if answers:
            event.update(doubt_questions=answers, owner_answer=event["actor_raw"].lower() in owners)
        yield dict(event, trusted=event["actor_raw"] in trusted, agent_reply=reply)


def pr_doubt_replies(conn, item_id):
    return conn.execute("""
        SELECT r.action_id, r.body, r.sent_url, a.started_at, e.github_id,
               NOT EXISTS (
                   SELECT 1 FROM agent_action newer WHERE newer.work_item_id = a.work_item_id
                     AND newer.id > a.id AND newer.model_asked = 1 AND newer.result IS NOT NULL
               ) AS latest
        FROM work_reply r JOIN agent_action a ON a.id = r.action_id
        LEFT JOIN work_event e ON e.id = r.event_id
        WHERE a.work_item_id = ? AND r.sent_url <> '' AND (r.body LIKE ? OR r.body LIKE ?)
          AND r.body LIKE '% Reply here %.'
        ORDER BY r.id
    """, (item_id, *(f"{prefix} %" for prefix in PR_DOUBT_PREFIXES))).fetchall()


def mark_handled(conn, action_id, event_ids):
    conn.executemany("UPDATE work_event SET handled_by_action_id = ? WHERE id = ? AND handled_by_action_id IS NULL",
                     ((action_id, event_id) for event_id in event_ids))


def refresh_pr_turn(conn, item, *, at, mode):
    details = json.loads(item["details"])
    pr = dict(state=item["github_state"], draft=item["draft"], review_state=item["review_state"],
              checks_state=item["checks_state"], merge_status=details.get("merge_status", "unknown"),
              ci_unread=details.get("ci_unread", False), approved_head=details.get("approved_head", False))
    owners, _ = owner_logins(conn, item["project_id"])
    events = [e for e in agent_events(conn, item) if (e["actor_raw"].lower() not in owners or e.get("doubt_questions"))
              and not e["agent_reply"] and e["github_id"] not in details.get("deleted_inputs", ())]
    actions = [dict(row) for row in conn.execute("SELECT * FROM agent_action WHERE work_item_id = ?", (item["id"],))]
    result = state.pr_state(pr, events=events, escalations=_open_escalations(conn, item["id"]), actions=actions,
                            reviews=details.get("reviewers", ()), control=agent_control(conn, item), mode=mode)
    turn_person = None
    if result.turn == "OWNER":
        turn_person = owner_person_id(conn, item["project_id"])
    elif result.reviewer:
        turn_person = _team(conn, item["project_id"]).get(result.reviewer.lower(), (None, False))[0]
    details["turn_reviewer"] = result.reviewer
    conn.execute("UPDATE work_item SET state = ?, turn = ?, turn_person_id = ?, details = ?, "
                 "changed_at = CASE WHEN state <> ? THEN max(changed_at, ?) ELSE changed_at END WHERE id = ?",
                 (result.state, result.turn, turn_person, json.dumps(details), result.state, at, item["id"]))


def _issue_turn(conn, item_id, row, escalations, closing, actions, control, mode):
    outcome = conn.execute("""
        SELECT e.kind, a.choice FROM escalation_answer a JOIN escalation e ON e.id = a.escalation_id
        WHERE e.work_item_id = ? AND e.state = 'ANSWERED' AND e.kind IN ('PLAN', 'CLOSE', 'APPROVE_PUSH', 'RULE')
        ORDER BY a.id DESC LIMIT 1
    """, (item_id,)).fetchone()
    choice = answer_choice(outcome["kind"], outcome["choice"]) if outcome else ""
    latest = next((a for a in actions if a["kind"] in ("WORK_ISSUE", "PLAN_ISSUE")), None)
    working = latest and latest["kind"] == "WORK_ISSUE" and latest["result"] in (None, "PREPARED", "PUSHED")
    no_change = latest and latest["kind"] == "PLAN_ISSUE" and latest["result"] == "NO_CHANGE"
    return state.issue_state(row, escalations=escalations, closing_pr=closing,
                             in_work=choice in ("approve", "change the plan") or bool(working),
                             not_for_agent=choice in ("not for agent", "not for the agent", "keep it open", "post it",
                                                      "ignore this input", "drop it") or bool(no_change),
                             control=dict(control, paused=control["paused"] or mode == "OFF"), mode=mode)


def refresh_issue_turn(conn, item_id, *, at):
    item = conn.execute("SELECT w.*, s.project_id FROM work_item w JOIN source s ON s.id = w.source_id "
                        "WHERE w.id = ?", (item_id,)).fetchone()
    details = json.loads(item["details"])
    closing = state.State("DRAFT", "OWNER") if details.get("closing_pr") else None
    actions = conn.execute("SELECT * FROM agent_action WHERE work_item_id = ? ORDER BY id DESC", (item_id,))
    result = _issue_turn(conn, item_id, {"state": item["github_state"]}, _open_escalations(conn, item_id), closing,
                         actions, agent_control(conn, item), _agent_mode(conn, item["source_id"]))
    owner = owner_person_id(conn, item["project_id"]) if result.turn == "OWNER" else None
    conn.execute("""
        UPDATE work_item SET state = ?, turn = ?, turn_person_id = ?,
          changed_at = CASE WHEN state <> ? THEN max(changed_at, ?) ELSE changed_at END
        WHERE id = ?
    """, (result.state, result.turn, owner, result.state, at, item_id))


def _observed_events(item, previous, payload, team, trusted):
    def event(github_id, kind, raw, *, body="", actor=None):
        actor = actor or raw.get("user") or raw.get("actor") or {}
        actor_login = login(actor)
        person_id, _ = team.get(actor_login, (None, False))
        return {"github_id": github_id, "kind": kind, "actor_raw": actor.get("login") or "",
                "actor_person_id": person_id, "trusted": int(actor_login in trusted),
                "body": body or raw.get("body") or "", "path": raw.get("path") or "",
                "line": raw.get("line") or raw.get("original_line"), "url": raw.get("html_url") or item["url"],
                "at": raw.get("submitted_at") or raw.get("created_at") or item["checked_at"]}

    if item["kind"] != "REVIEW_OWED":
        for field, kind in INPUT_FIELDS.items():
            for raw in object_list(payload.get(field)):
                if raw.get("state") == "PENDING" or not raw.get("id"):
                    continue
                yield event(f"{field}:{raw['id']}", kind, raw)
        for raw in payload.get("timeline", ()):
            if item["kind"] == "ISSUE" and raw.get("event") == "assigned" and raw.get("id"):
                yield event(f"timeline:{raw['id']}", "ASSIGNED", raw, body=(raw.get("assignee") or {}).get("login", ""))

    def changed(value, kind):
        key = f"{item['source_id']}:{item['kind']}:{item['number']}:{kind}:{value}:{item['checked_at']}"
        return event(key, kind, {}, body=value)

    if previous and item["github_state"] != previous["github_state"] and item["github_state"] in ("MERGED", "CLOSED"):
        yield changed(item["github_state"], "CLOSED")
    if item["kind"] == "PR" and item["github_state"] == "OPEN":
        if previous and item["head_sha"] and item["head_sha"] != previous["head_sha"]:
            yield changed(item["head_sha"], "PUSH")
        if not previous or (item["checks_state"], item["head_sha"]) != (previous["checks_state"], previous["head_sha"]):
            if item["checks_state"] in ("FAILING", "PASSING"):
                yield changed(item["checks_state"], "CHECK_FAILED" if item["checks_state"] == "FAILING" else "CHECK_PASSED")
        if not previous or item["merge_state"] != previous["merge_state"]:
            if item["merge_state"] != "UNKNOWN" or previous:
                yield changed(item["merge_state"], "CONFLICT" if item["merge_state"] == "CONFLICT" else "MERGE_STATE")


def _belongs(item, owners):
    details = json.loads(item["details"])
    author = item["author_raw"].lower()
    if item["kind"] == "REVIEW_OWED":
        return author not in owners and bool(owners.intersection(details.get("owner_logins", ())))
    field = "assignees" if item["kind"] == "PR" else "owner_logins"
    return author in owners or any(assignee.lower() in owners for assignee in details.get(field, ()))


def _stale_escalations(conn, item, item_id, events, deleted, control, closing_pr, at, trusted):
    remaining = []
    removed = set(deleted)
    event_actors = {}
    for event in events:
        event_actors[str(event["id"])] = event["actor_raw"]
        if event["github_id"] in deleted or event["github_id"] in control["dismissed"] or str(event["id"]) in control["dismissed"]:
            removed.update((str(event["id"]), event["github_id"]))
    for escalation in _open_escalations(conn, item_id):
        context = json.loads(escalation["context"])
        kind = escalation["kind"]
        head = context.get("head_sha") or escalation["start_sha"]
        if control["owner_takes"] and conn.execute("""
            SELECT 1 FROM escalation_answer WHERE escalation_id = ?
              AND replace(lower(trim(choice)), '’', '''') = 'i''ll do it myself'
        """, (escalation["id"],)).fetchone():
            conn.execute("UPDATE escalation SET state = 'ANSWERED', closed_at = ? WHERE id = ?", (at, escalation["id"]))
            continue
        stale = (item["github_state"] != "OPEN" or control["owner_takes"] or not item["active"]
                 or bool(_event_ids(escalation) & removed)
                 or (item["kind"] == "PR" and (kind in ("APPROVE_PUSH", "APPROVE_MERGE") or escalation["action_kind"] == "RESOLVE_CONFLICT") and head
                     and item["head_sha"] != head)
                 or (kind == "APPROVE_MERGE" and (item["base"] != context.get("base") or item["draft"]))
                 or ((kind == "CHECKS" or escalation["action_kind"] == "FIX_CHECKS") and item["checks_state"] == "PASSING")
                 or (escalation["action_kind"] == "RESOLVE_CONFLICT" and item["merge_state"] in ("CLEAN", "BLOCKED"))
                 or (item["kind"] == "ISSUE" and closing_pr is not None))
        if not stale and escalation["rule"] == "R-W6 case 4" and escalation["answered_at"] is None:
            event_ids = context.get("event_ids", ())
            if event_ids:
                stale = all(str(event_id) in event_actors and event_actors[str(event_id)] in trusted
                            for event_id in event_ids)
            elif item["kind"] == "ISSUE":
                stale = item["author_raw"] in trusted
        if stale:
            conn.execute("UPDATE escalation SET state = 'STALE', closed_at = ? WHERE id = ?", (at, escalation["id"]))
            conn.execute("""
                UPDATE agent_action SET result = 'ABANDONED', ended_at = ?, summary = 'The prepared change is stale.'
                WHERE id = ? AND result = 'PREPARED' AND prepared_sha <> ?
            """, (at, escalation["action_id"], item["head_sha"]))
        else:
            remaining.append(escalation)
    return remaining


def update_item(conn, source, row, payload, kind, owners, reviews, at, *, closing_pr=None, observed=True):
    number = row["number"]
    previous = conn.execute("SELECT * FROM work_item WHERE source_id = ? AND kind = ? AND number = ?",
                            (source["id"], kind, number)).fetchone()
    is_issue = kind == "ISSUE"
    raw = payload if is_issue else payload["pr"]
    author = login(raw.get("user"))
    assignees = {login(person) for person in [*(raw.get("assignees") or []), raw.get("assignee")]} - {""}
    participants = assignees if kind != "REVIEW_OWED" else {
        login(person) for person in raw.get("requested_reviewers") or []} - {""}
    active = (review_owed(raw, owners) if kind == "REVIEW_OWED"
              else author in owners or bool(owners & assignees))
    github_state = row["state"].upper()
    if not previous and (github_state != "OPEN" or not active):
        return None
    if previous and not active and not _belongs(previous, owners):
        return None
    previous_details = json.loads(previous["details"]) if previous else {}
    detail_logins = participants
    if github_state != "OPEN":
        detail_logins |= set(previous_details.get("owner_logins", ()))
    details = {"active": active, "owner_logins": sorted(detail_logins),
               "assignees": row.get("assignees", "").split(";") if row.get("assignees") else [],
               "labels": row.get("labels", "").split(";") if row.get("labels") else [], "reviewers": reviews,
               "requested_teams": [team.get("name") or team.get("slug") for team in raw.get("requested_teams") or []],
               "closing_pr": closing_pr["item"] if closing_pr else None, "updated_at": raw.get("pmd_updated_at") or raw.get("updated_at") or "",
               "additions": raw.get("additions"), "deletions": raw.get("deletions"), "changed_files": raw.get("changed_files")}
    if kind == "PR":
        threads = dict(previous_details.get("review_comment_threads", {}))
        threads.update({str(comment["id"]): str(comment["in_reply_to_id"])
                        for comment in object_list(payload.get("review_comments"))
                        if comment.get("id") and comment.get("in_reply_to_id")})
        details.update(merge_observation(payload), merge_status=row.get("merge_status", "unknown"),
                       ci_unread=row.get("ci_unread", False), fork=not owner_pull(raw, {author}),
                       assignees=sorted(detail_logins), review_comment_threads=threads)
    item = {"source_id": source["id"], "kind": kind, "number": number, "title": row["title"],
            "url": row["src_url"] or item_url(source["github_repo"], "ISSUE" if is_issue else "PR", number),
            "author_raw": (raw.get("user") or {}).get("login") or "", "github_state": github_state,
            "draft": row.get("draft", 0), "base": row.get("base", ""), "head": row.get("head", ""),
            "head_sha": row.get("head_sha", ""), "merge_state": state.merge_state(row.get("merge_status")),
            "checks_state": row.get("checks_state", "NONE"), "review_state": row.get("review_state", "NONE"),
            "checked_at": at if observed or not previous else previous["checked_at"],
            "changed_at": max(at, previous["changed_at"]) if previous else at,
            "state": previous["state"] if previous else "IDLE", "turn": previous["turn"] if previous else "NOBODY",
            "turn_person_id": previous["turn_person_id"] if previous else None, "details": json.dumps(details),
            "active": (owner_issue(raw, owners) if is_issue else owner_pull(raw, owners) if kind == "PR" else active)}
    item_id = upsert_item(conn, item)
    team = _team(conn, source["project_id"])
    trusted = trusted_logins(conn, source["project_id"], source["id"])
    if observed:
        insert_events(conn, item_id, _observed_events(item, previous, payload, team, trusted))
    events = _events(conn, item_id)
    control = state.controls(_controls(conn, item), paused=conn.execute(
        "SELECT 1 FROM setting WHERE key = 'agent_paused' AND lower(value) IN ('1', 'true', 'on', 'yes')"
    ).fetchone() is not None)
    deleted = set(payload.get("deleted_inputs", ()))
    if kind == "PR" and observed:
        observed_reviews = object_list(payload.get("reviews"))
        if isinstance(observed_reviews, list):
            reviews_seen = {f"reviews:{r['id']}" for r in observed_reviews if r.get("id") and r.get("state") != "DISMISSED"}
            deleted.update(e["github_id"] for e in events if e["kind"] == "REVIEW" and e["github_id"] not in reviews_seen)
    if kind in ("PR", "ISSUE"):
        seen = {f"{field}:{raw['id']}" for field in ("comments", "review_comments")
                for raw in object_list(payload.get(field)) if raw.get("id")}
        deleted.update(set(previous_details.get("deleted_inputs", ())) - seen)
        details["deleted_inputs"] = sorted(deleted)
    escalations = _stale_escalations(conn, item, item_id, events, deleted, control, closing_pr, at, trusted)
    actions = [dict(a) for a in conn.execute("SELECT * FROM agent_action WHERE work_item_id = ? ORDER BY id DESC", (item_id,))]
    mode = _agent_mode(conn, source["id"])
    if is_issue:
        classification = _issue_turn(conn, item_id, row, escalations, closing_pr["classification"] if closing_pr else None,
                                     actions, control, mode)
    elif kind == "PR":
        scoped = {**item, "id": item_id, "project_id": source["project_id"]}
        live = [e for e in agent_events(conn, scoped) if e["github_id"] not in deleted
                and (e["actor_raw"].lower() not in owners or e.get("doubt_questions")) and not e["agent_reply"]]
        classification = state.pr_state(row, events=live, escalations=escalations, actions=actions, reviews=reviews,
                                        control=control, mode=mode)
    else:
        classification = state.State(github_state, "OWNER" if github_state == "OPEN" and active else "NOBODY")
    details["turn_reviewer"] = classification.reviewer
    turn_person = team.get(classification.reviewer.lower(), (None, False))[0]
    if classification.turn == "OWNER":
        turn_person = owner_person_id(conn, source["project_id"])
    upsert_item(conn, dict(item, state=classification.state, turn=classification.turn,
                          turn_person_id=turn_person, details=json.dumps(details)))
    return classification

_WORK_SCOPE = """SELECT w.*, s.key AS source_key, s.github_repo AS repository,
                       p.key AS project_key, p.name AS project, p.id AS project_id, ps.colour,
                       coalesce(a.input_from, 'TEAM') AS input_from,
                       coalesce(a.mode, 'OFF') AS agent_mode, person.display_name AS turn_person
                FROM work_item w JOIN source s ON s.id = w.source_id
                JOIN project p ON p.id = s.project_id JOIN project_setting ps ON ps.project_id = p.id
                LEFT JOIN source_agent a ON a.source_id = s.id LEFT JOIN person ON person.id = w.turn_person_id
                WHERE s.enabled AND p.state = 'ACTIVE' AND (? IS NULL OR p.key = ?)"""


def _items(conn, project_key):
    items = []
    owners_by_project = {}
    for row in conn.execute(_WORK_SCOPE + " ORDER BY w.changed_at DESC, s.github_repo, w.number, w.kind",
                            (project_key, project_key)):
        pid = row["project_id"]
        if pid not in owners_by_project:
            owners_by_project[pid] = owner_logins(conn, pid)[0]
        if not _belongs(row, owners_by_project[pid]):
            continue
        details = json.loads(row["details"])
        if not details.get("active") and (row["github_state"] == "OPEN" or row["kind"] == "REVIEW_OWED"):
            continue
        items.append(dict(row, details=details))
    return items


def _item_list(conn, project_key, predicate):
    return {"items": [item for item in _items(conn, project_key) if predicate(item)],
            "reason": _scope_reason(conn, project_key)}


def visible_item(conn, item_id):
    return next((item for item in _items(conn, None)
                 if item["id"] == item_id and item["kind"] in ("PR", "ISSUE")), None)


def agent_queue(conn, now, *, data_dir=None, project_key=None):
    from ..work.queue import snapshot

    return snapshot(conn, now, data_dir=data_dir, project_key=project_key)


def my_prs(conn, project_key=None):
    return _item_list(conn, project_key, lambda item: item["kind"] == "PR")


def my_issues(conn, project_key=None):
    return _item_list(conn, project_key, lambda item: item["kind"] == "ISSUE")


def reviews_owed(conn, project_key=None):
    return _item_list(conn, project_key, lambda item: item["kind"] == "REVIEW_OWED" and item["github_state"] == "OPEN")


def waiting_on_others(conn, project_key=None):
    return _item_list(conn, project_key, lambda item: item["github_state"] == "OPEN" and item["turn"] == "REVIEWER")


def needs_you(conn, project_key=None, *, snapshot_id=None):
    items = _items(conn, project_key)
    escalations = [{"kind": "ESCALATION", "item": item, "escalation": escalation}
                   for item in items if item["github_state"] == "OPEN"
                   for escalation in _open_escalations(conn, item["id"])]
    ready = [{"kind": "READY_TO_MERGE", "item": item} for item in items
             if item["kind"] == "PR" and item["state"] == "READY_TO_MERGE"]
    owed = [{"kind": "REVIEW_OWED", "item": item} for item in items
            if item["kind"] == "REVIEW_OWED" and item["github_state"] == "OPEN"]
    gates = [{"kind": "GATE", "gate": dict(gate)} for gate in conn.execute("""
        SELECT g.*, p.key AS project_key, pr.value AS proposal
        FROM proposal pr
        JOIN gate g ON g.id = pr.gate_id JOIN project p ON p.id = g.project_id
        WHERE pr.snapshot_id = coalesce(?, (SELECT snapshot_id FROM current_snapshot))
          AND p.state = 'ACTIVE' AND (? IS NULL OR p.key = ?) AND g.closed_at IS NULL AND g.outcome = ''
          AND pr.value IS NOT (SELECT value FROM confirmation WHERE gate_id = g.id ORDER BY id DESC LIMIT 1)
        ORDER BY g.date, p.key, g.key
    """, (snapshot_id, project_key, project_key))]
    rows = escalations + ready + owed + gates
    return {"items": rows, "count": len(rows), "reason": _scope_reason(conn, project_key)}


def _detail_items(conn, source_key, kind, number, project_key):
    return [item for item in _items(conn, project_key)
            if (item["source_key"], item["kind"], item["number"]) == (source_key, kind.upper(), number)]


def work_item_detail(conn, source_key, kind, number, *, project_key=None):
    candidates = _detail_items(conn, source_key, kind, number, project_key)
    if len(candidates) != 1:
        reason = _scope_reason(conn, project_key)
        return {"item": None, "reason": reason or ("Choose a source unique to one project." if candidates else "Work item not found.")}
    item = candidates[0]
    item_id = item["id"]
    escalations = _open_escalations(conn, item_id)
    return {"item": item, "events": _events(conn, item_id),
            "agent_actions": [dict(a) for a in conn.execute("SELECT * FROM agent_action WHERE work_item_id = ? ORDER BY id DESC", (item_id,))],
            "escalation": escalations[0] if escalations else None, "open_escalations": escalations,
            "escalation_history": [dict(e) for e in conn.execute("SELECT * FROM escalation WHERE work_item_id = ? ORDER BY id DESC", (item_id,))],
            "controls": _controls(conn, item), "details": item["details"], "reason": "",
            "links": [link for link in _graph_links(conn, _current_snapshot(conn), _items(conn, None))
                      if (item["source_id"], "PR" if item["kind"] == "REVIEW_OWED" else item["kind"], number) in endpoints(link)]}


def _current_snapshot(conn):
    return conn.execute("SELECT s.* FROM current_snapshot c JOIN snapshot s ON s.id = c.snapshot_id").fetchone()


def _graph_links(conn, snapshot, items):
    stamp = snapshot["created_at"] if snapshot else ""
    snapshot_links = [dict(row) for row in conn.execute("SELECT * FROM link WHERE snapshot_id = ? ORDER BY rowid",
                                                       (snapshot["id"] if snapshot else None,))]
    live = [dict(row) for row in conn.execute("SELECT * FROM work_link WHERE seen_at > ? OR gone_at > ? ORDER BY id", (stamp, stamp))]
    owner_keys = {(item["source_id"], item["kind"], item["number"]) for item in items if item["kind"] != "REVIEW_OWED"}
    # A gone row is evidence that an empty replacement is newer, too.
    newer = {key for link in live for key in endpoints(link) if key in owner_keys}
    replacements = {}
    if newer:
        for row in conn.execute("SELECT * FROM work_link WHERE gone_at IS NULL ORDER BY id"):
            if newer.intersection(endpoints(row)):
                replacements[identity(row)] = dict(row)
    for link in snapshot_links:
        if not newer.intersection(endpoints(link)):
            replacements.setdefault(identity(link), link)
    return list(replacements.values())


def graph_data(conn, project_key=None, scope="mine", open_only=True, show_gates=False):
    """Return graph nodes and edges keyed by (source id, kind, number), with one hop from the selected scope."""
    items = _items(conn, None)
    snapshot = _current_snapshot(conn)
    snapshot_id = snapshot["id"] if snapshot else None
    sources = {s["id"]: dict(s) for s in conn.execute("""
        SELECT s.*, p.key AS project_key, ps.colour FROM source s JOIN project p ON p.id = s.project_id
        JOIN project_setting ps ON ps.project_id = p.id WHERE s.enabled AND p.state = 'ACTIVE' AND s.github_repo <> ''
    """)}
    nodes = {}
    prs = defaultdict(list)
    for table, kind in (("pr_state", "PR"), ("issue_state", "ISSUE")):
        for row in conn.execute(f"SELECT * FROM {table} WHERE snapshot_id = ?", (snapshot_id,)):
            sid = row["source_id"]
            if sid not in sources:
                continue
            source = sources[sid]
            key = sid, kind, row["number"]
            if kind == "PR":
                prs[source["project_id"]].append(row)
            nodes[key] = {"id": key, "kind": kind, "repository": source["github_repo"], "number": row["number"],
                          "title": row["title"], "state": row["state"].upper(), "open": row["state"].upper() == "OPEN",
                          "url": row["src_url"], "owner": False, "project_key": source["project_key"],
                          "colour": source["colour"], "changed_at": row["updated_at"]}
    for item in items:
        if item["kind"] == "REVIEW_OWED":
            continue
        key = item["source_id"], item["kind"], item["number"]
        nodes[key] = {"id": key, "kind": item["kind"], "repository": item["repository"], "number": item["number"],
                      "title": item["title"], "state": item["state"], "open": item["github_state"] == "OPEN",
                      "url": item["url"], "href": work_href(item), "owner": True, "project_key": item["project_key"],
                      "colour": item["colour"], "changed_at": item["changed_at"]}
    mine = scope.casefold() == "mine"
    seeds = {key for key, node in nodes.items() if (not mine or node["owner"])
             and (not project_key or node["project_key"] == project_key) and (not open_only or node["open"])}
    edges = []
    for link in _graph_links(conn, snapshot, items):
        start, target = endpoints(link)
        if start not in nodes and (start[0] is not None and start[0] not in sources or target not in nodes):
            continue
        for key in (start, target):
            if key in nodes:
                continue
            source = sources.get(key[0])
            if source:
                nodes[key] = {"id": key, "kind": key[1], "number": key[2], "repository": source["github_repo"],
                              "url": item_url(source["github_repo"], key[1], key[2]), "project_key": source["project_key"]}
            elif key[0] is None:
                nodes[key] = {"id": key, "kind": "OUTSIDE", "url": link["to_url"]}
        if start in nodes and target in nodes:
            edges.append(dict(link, source=start, target=target))
    if show_gates:
        _graph_gates(conn, nodes, edges, prs, snapshot_id)
    # In Mine, include its neighbours. The project and open filters select the
    # starting items. Everyone keeps those filters on items across the graph.
    selected = set(seeds)
    for edge in edges:
        start, target = edge["source"], edge["target"]
        if start in seeds and (mine or nodes[target]["kind"] in ("OUTSIDE", "GATE")):
            selected.add(target)
        if target in seeds and (mine or nodes[start]["kind"] == "OUTSIDE"):
            selected.add(start)
    return {"nodes": [node for key, node in nodes.items() if key in selected],
            "links": [edge for edge in edges if edge["source"] in selected and edge["target"] in selected],
            "reason": _scope_reason(conn, project_key) if mine else ""}


def work_href(item):
    page = "pulls" if item["kind"] == "PR" else "issues"
    return f"/work/{page}/{quote(item['source_key'], safe='')}/{item['number']}?p={quote(item['project_key'], safe='')}"


def _graph_gates(conn, nodes, edges, prs, snapshot_id):
    from ..rules.links import evidence_subjects

    for gate in conn.execute("SELECT g.*, p.key AS project_key FROM gate g JOIN project p ON p.id = g.project_id WHERE p.state = 'ACTIVE'"):
        key = None, "GATE", gate["id"]
        links = conn.execute(
            "SELECT l.* FROM evidence_link l JOIN evidence_item e ON e.id = l.evidence_item_id WHERE e.gate_id = ?",
            (gate["id"],),
        )
        tasks = list(conn.execute("SELECT key, gate_key FROM task_state WHERE snapshot_id = ? AND project_id = ?",
                                  (snapshot_id, gate["project_id"])))
        tasks += list(conn.execute("SELECT key, gate_key FROM hand_task WHERE project_id = ?", (gate["project_id"],)))
        subjects = evidence_subjects(links, tasks, prs[gate["project_id"]])
        for kind, subject in sorted(subjects):
            if kind != "PR":
                continue
            sid, number = map(int, subject.split("#"))
            start = sid, "PR", number
            if start in nodes:
                nodes[key] = {"id": key, "kind": "GATE", "title": gate["name"], "number": gate["id"],
                              "state": gate["outcome"], "project_key": gate["project_key"], "repository": gate["key"]}
                edges.append({"source": start, "target": key, "kind": "EVIDENCE_FOR", "read_by": "HAND"})
