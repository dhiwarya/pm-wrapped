"""Database-backed selection shared by the work tick and its queue."""

import json
import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

from ..data import work
from ..rules import schedule
from . import decide

DAY_LIMIT = 2
ACTION_WORDS = {
    "CHAT": "Answer your chat message",
    "ANSWER": "Apply your answer",
    "SEND_REPLY": "Post replies",
    "RESOLVE_CONFLICT": "Resolve conflicts",
    "APPLY_INPUT": "Apply review feedback",
    "FIX_CHECKS": "Fix failing checks",
    "UPDATE_BRANCH": "Update branch",
    "MERGE": "Merge",
    "PLAN_ISSUE": "Plan issue",
    "WORK_ISSUE": "Implement issue plan",
    "OPEN_PR": "Open draft PR",
    "DELIVER": "Open draft PR",
}


def day_bounds(now):
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return work.stamp(start), work.stamp(start + timedelta(days=1))


def spend(conn, now):
    daily = float(work.setting(conn, "agent_daily_budget_usd"))
    raised = conn.execute("""
        SELECT max(json_extract(context, '$.daily_budget_usd')) FROM escalation
        WHERE kind = 'LIMIT' AND state = 'ANSWERED' AND json_extract(context, '$.limit_day') = ?
    """, (now.date().isoformat(),)).fetchone()[0]
    if raised is not None:
        daily = max(daily, raised)
    spent, count = conn.execute("""
        SELECT coalesce(sum(model_cost), 0), count(*) FROM agent_action WHERE started_at >= ? AND started_at < ?
    """, day_bounds(now)).fetchone()
    return daily, spent, count


def cents(amount):
    return math.floor(amount * 100 + 1e-8) / 100


def budget(conn, daily, spent):
    return cents(min(float(work.setting(conn, "agent_action_budget_usd")), daily - spent))


def attempts(conn, item, kind, now):
    return conn.execute("""
        SELECT count(*) FROM agent_action a WHERE a.work_item_id = ? AND a.kind = ? AND a.kind <> 'CHAT'
          AND a.started_at >= ? AND a.started_at < ? AND a.model_asked = 1
          AND NOT EXISTS (
            -- A try stops counting once the agent has run the owner's answer to its escalation.
            SELECT 1 FROM escalation e JOIN agent_action r ON r.answers_escalation_id = e.id
            WHERE e.action_id = a.id
          )
    """, (item["id"], kind, *day_bounds(now))).fetchone()[0]


def attempt_limit(conn):
    return min(DAY_LIMIT, max(1, int(work.setting(conn, "agent_attempts_per_day", "2"))))


def stacked(conn, item):
    return conn.execute("""
        SELECT 1 FROM work_link l LEFT JOIN work_item below
          ON below.source_id = l.to_source_id AND below.kind = 'PR' AND below.number = l.to_number
        LEFT JOIN current_snapshot cs ON 1 = 1
        LEFT JOIN pr_state p ON p.snapshot_id = cs.snapshot_id AND p.source_id = l.to_source_id AND p.number = l.to_number
        WHERE l.from_source_id = ? AND l.from_number = ? AND l.from_kind = 'PR' AND l.kind = 'STACKED_ON'
          AND l.gone_at IS NULL AND (below.github_state = 'OPEN' AND below.merge_state = 'CONFLICT'
                                    OR p.state = 'OPEN' AND p.merge_status = 'dirty')
    """, (item["source_id"], item["number"])).fetchone() is not None


def answers(conn, item):
    return [dict(row) for row in conn.execute("""
        SELECT e.*, a.choice, a.text FROM escalation e JOIN escalation_answer a ON a.escalation_id = e.id
        WHERE e.work_item_id = ? AND e.state = 'OPEN' ORDER BY a.id
    """, (item["id"],))]


def approved_plan(conn, item):
    row = conn.execute("""
        SELECT e.*, a.choice, a.text FROM escalation e JOIN escalation_answer a ON a.escalation_id = e.id
        WHERE e.work_item_id = ? AND e.kind = 'PLAN' AND e.state = 'ANSWERED'
        ORDER BY e.id DESC LIMIT 1
    """, (item["id"],)).fetchone()
    return dict(row) if row and work.answer_choice("PLAN", row["choice"]) in {"approve", "change the plan"} else None


def trusted_authors(conn, item):
    return work.trusted_logins(conn, item["project_id"], item["source_id"])


def _issue_choice(conn, item, approved):
    latest = conn.execute("""
        SELECT * FROM agent_action WHERE work_item_id = ? AND kind = 'WORK_ISSUE' ORDER BY id DESC LIMIT 1
    """, (item["id"],)).fetchone()
    if latest and latest["result"] == "PREPARED":
        return 1, "DELIVER", dict(latest)
    if latest and latest["result"] == "PUSHED":
        return None
    limit_answered = latest and conn.execute("""
        SELECT 1 FROM escalation WHERE action_id = ? AND kind = 'LIMIT' AND state = 'ANSWERED'
    """, (latest["id"],)).fetchone()
    if approved and (not latest or latest["result"] == "FAILED" or limit_answered):
        return 2, "WORK_ISSUE", approved
    if item["state"] == "NEW":
        return 3, "PLAN_ISSUE", None
    return None


def pr_version(details):
    return json.dumps(details.get("merge_version"), separators=(",", ":"))


def next_github_action(conn, item, details, now):
    """Return the next GitHub action, an applicable merge answer, or the reason to wait."""
    if not details.get("active") or details.get("fork"):
        return None, None, "Waiting for an eligible owner PR", None
    if details.get("raw_merge_status") == "behind" and item["mode"] != "OFF" and item["head_sha"]:
        update = conn.execute("""
            SELECT result FROM agent_action WHERE work_item_id = ? AND kind = 'UPDATE_BRANCH' AND start_sha = ?
        """, (item["id"], item["head_sha"])).fetchone()
        if update:
            reason = ("Waiting for GitHub to update the branch" if update["result"] in ("PUSHED", None)
                      else "Waiting for the PR head to change before asking GitHub to update the branch")
            return None, None, reason, None
        return "UPDATE_BRANCH", None, "", None
    if reason := decide.merge_hold(item, details, now):
        return None, None, reason, None
    open_cards = conn.execute("""
        SELECT e.*, a.choice FROM escalation e LEFT JOIN escalation_answer a ON a.escalation_id = e.id
        WHERE e.work_item_id = ? AND e.state = 'OPEN' ORDER BY e.kind = 'APPROVE_MERGE', e.id
    """, (item["id"],)).fetchall()
    if open_cards:
        card = dict(open_cards[0])
        context = json.loads(card["context"])
        if (len(open_cards) == 1 and card["kind"] == "APPROVE_MERGE" and card["choice"]
                and work.answer_choice(card["kind"], card["choice"]) == "merge"
                and context.get("head_sha") == item["head_sha"] and context.get("base") == item["base"]):
            return "MERGE", card, "", None
        return "MERGE", None, "Waiting for your answer", card["id"]
    previous = conn.execute("""
        SELECT result, pr_version FROM agent_action WHERE work_item_id = ? AND kind = 'MERGE' ORDER BY id DESC LIMIT 1
    """, (item["id"],)).fetchone()
    if previous and previous["result"] == "MERGED":
        return None, None, "Merged", None
    if previous and previous["pr_version"] == pr_version(details):
        return None, None, "Waiting for the PR to change before merging", None
    return "MERGE", None, "", None


@dataclass
class Candidate:
    priority: int
    kind: str
    item: dict
    events: list
    record: dict | None
    reason: str
    escalation_id: int | None
    take_slot: bool


def _candidate(conn, item, now, provider, available, max_attempts):
    details = json.loads(item["details"])
    owners, _ = work.owner_logins(conn, item["project_id"])
    issue = item["kind"] == "ISSUE"
    if issue:
        if details.get("closing_pr") or not owners.intersection(details.get("owner_logins", ())):
            return None
    elif item["author_raw"].lower() not in owners:
        return None
    control = work.agent_control(conn, item)
    answered = [answer for answer in answers(conn, item) if answer["kind"] != "APPROVE_MERGE"]
    waiting = conn.execute("""
        SELECT id, state FROM escalation WHERE work_item_id = ? AND kind <> 'APPROVE_MERGE'
          AND (state = 'OPEN' OR json_extract(context, '$.wait_day') = ?)
        ORDER BY state = 'OPEN' DESC, id LIMIT 1
    """, (item["id"], now.date().isoformat())).fetchone()
    lower = not issue and stacked(conn, item)
    fork = not issue and details.get("fork", False)
    events, record = [], None
    github_reason, github_escalation = "", None
    waiting_for_pr_reply = False
    if issue:
        if answered:
            priority, kind, record = 0, "ANSWER", answered[0]
        elif item["state"] == "NOT_FOR_AGENT" and not control["owner_takes"]:
            return None
        else:
            approved = approved_plan(conn, item)
            proposed = _issue_choice(conn, item, approved)
            if proposed:
                priority, kind, record = proposed
            elif waiting or control["owner_takes"]:
                priority, kind = (2, "WORK_ISSUE") if approved else (3, "PLAN_ISSUE")
            else:
                return None
    else:
        events = decide.pending_inputs(work.agent_events(conn, item), owners=owners, dismissed=control["dismissed"],
                                       deleted=details.get("deleted_inputs", ()))
        pending = conn.execute("""
            SELECT a.* FROM agent_action a JOIN work_reply r ON r.action_id = a.id
            WHERE a.work_item_id = ? AND r.sent_url IS NULL
              AND (a.result = 'PUSHED' OR (a.result = 'NO_CHANGE' AND a.kind IN ('APPLY_INPUT', 'RESOLVE_CONFLICT', 'FIX_CHECKS')))
            ORDER BY a.id LIMIT 1
        """, (item["id"],)).fetchone()
        message = (work.pending_chat(conn, item["id"])
                   if item["github_state"] == "OPEN" and work.chat_available(dict(item, details=details), owners) else None)
        chat_budget_blocked = provider == "claude" and available < 0.01
        # A budget hold must allow the owner to answer a LIMIT card and raise the budget.
        if chat_budget_blocked and answered:
            message = None
        kind = decide.choose_action(item, events, has_chat=message is not None,
                                    has_answer=bool(answered), has_reply=bool(pending),
                                    control={"paused": False, "owner_takes": False})
        if kind == "CHAT":
            record = dict(message)
        elif kind == "ANSWER":
            record = answered[0]
        elif kind == "SEND_REPLY":
            record = dict(pending)
        if not kind:
            kind, record, github_reason, github_escalation = next_github_action(conn, item, details, now)
            if not kind:
                return None
        if kind in ("RESOLVE_CONFLICT", "FIX_CHECKS"):
            last = conn.execute("""
                SELECT a.result, a.start_sha, EXISTS (SELECT 1 FROM work_reply WHERE action_id = a.id) AS asked
                FROM agent_action a WHERE a.work_item_id = ? AND a.kind = ? ORDER BY a.id DESC LIMIT 1
            """, (item["id"], kind)).fetchone()
            if last and last["result"] == "NO_CHANGE" and last["start_sha"] == item["head_sha"] and last["asked"]:
                waiting_for_pr_reply = not events
            else:
                events = []
        elif kind not in ("ANSWER", "APPLY_INPUT"):
            events = []
        priority = decide.ORDER[kind]

    reason, escalation_id, take_slot = "", None, True
    if control["paused"]:
        reason, take_slot = "Paused", False
    elif control["owner_takes"]:
        reason, take_slot = "You took it over", False
    elif fork:
        reason, take_slot = "From a fork", False
    elif kind not in ("ANSWER", "CHAT") and (issue or kind != "SEND_REPLY") and waiting:
        take_slot = False
        if waiting["state"] == "OPEN":
            reason, escalation_id = "Waiting for your answer", waiting["id"]
        else:
            reason = "Waiting until tomorrow"
    elif github_reason:
        reason, escalation_id, take_slot = github_reason, github_escalation, False
    elif kind not in ("ANSWER", "CHAT", "SEND_REPLY") and lower:
        reason, take_slot = "Waiting for a lower stacked PR", False
    elif waiting_for_pr_reply:
        reason, take_slot = "Waiting for a reply on the PR", False
    elif kind in ("CHAT", "PLAN_ISSUE", "WORK_ISSUE", "RESOLVE_CONFLICT", "APPLY_INPUT", "FIX_CHECKS"):
        blocked = decide.blocked_before_action(kind=kind, fork=False, stacked=False,
                                               events=events,
                                               attempts=attempts(conn, item, kind, now), budget=available,
                                               max_attempts=max_attempts, provider=provider)
        if blocked:
            reason = {"R-W6 case 4": "Outside the project team", "R-W6 case 9": "USD budget left below 1 cent",
                      "R-W8": "Today's attempt limit reached"}[blocked[1]]
            # Other model actions still take a slot to record their existing escalation.
            if kind == "CHAT":
                take_slot = False
        elif issue and item["author_raw"] not in trusted_authors(conn, item):
            reason = "Outside the project team"
    return Candidate(priority, kind, item, events, record, reason, escalation_id, take_slot and item["mode"] != "OFF")


def pr_next_step(conn, item_id, now):
    item = work.agent_item(conn, item_id, include_off=True)
    if not item:
        return ""
    owners, _ = work.owner_logins(conn, item["project_id"])
    if item["author_raw"].lower() not in owners:
        return ""
    control = work.agent_control(conn, item)
    if control["paused"] or control["owner_takes"]:
        return "Paused" if control["paused"] else "You took it over"
    daily, spent, _ = spend(conn, now)
    candidate = _candidate(conn, item, now, work.agent_model(conn)["provider"], budget(conn, daily, spent), attempt_limit(conn))
    if candidate and candidate.reason:
        return candidate.reason
    if item["mode"] == "OFF":
        return "Merging is off for this repository"
    if not candidate:
        return next_github_action(conn, item, json.loads(item["details"]), now)[2]
    if candidate.kind == "UPDATE_BRANCH":
        return f"Will update the branch with `{item['base']}`"
    if candidate.kind == "MERGE":
        return "Will ask you to approve merging" if item["mode"] == "ASK" and not candidate.record else f"Will merge into `{item['base']}`"
    return ACTION_WORDS[candidate.kind]


def candidates(conn, now, *, item_ids=None, financials=None):
    """Select in feed order, then the exact per-feed priority and item order."""
    if item_ids is None:
        item_ids = [row[0] for row in conn.execute(
            "SELECT id FROM work_item WHERE github_state = 'OPEN' AND kind IN ('PR', 'ISSUE')"
        )]
    daily, spent, _ = financials if financials is not None else spend(conn, now)
    available = budget(conn, daily, spent)
    provider = work.agent_model(conn)["provider"]
    max_attempts = attempt_limit(conn)
    selected = []
    for item_id in item_ids:
        item = work.agent_item(conn, item_id, include_off=True)
        if item and (candidate := _candidate(conn, item, now, provider, available, max_attempts)):
            selected.append(candidate)
    return sorted(selected, key=lambda c: (c.item["kind"] == "ISSUE", c.priority, c.item["id"]))


def _next_cycle(conn, now):
    from ..run.controller import _due, tz_of

    zone = tz_of(conn)
    local = now.astimezone(zone)
    try:
        start, end = map(time.fromisoformat, work.setting(conn, "work_hours", schedule.WORK_HOURS).split("-"))
    except ValueError:
        return None, ()
    feeds = [name for name in ("PULLS", "ISSUES") if work.setting(conn, f"feed.{name.lower()}.enabled", "1") == "1"]
    if not feeds:
        return None, ()
    # This is the installed weekday systemd timer's 07..19:00/15 cadence.
    host = now.astimezone()
    first = host.replace(minute=host.minute // 15 * 15, second=0, microsecond=0) + timedelta(minutes=15)
    for step in range(7 * 24 * 4):
        moment = datetime.fromtimestamp(first.timestamp() + step * 900).astimezone()
        displayed = moment.astimezone(zone)
        if moment.weekday() < 5 and 7 <= moment.hour < 20 and start <= displayed.time() < end:
            due = tuple(feed for feed in feeds if _due(conn, feed, moment, zone))
            if due:
                return displayed, due
    return None, ()


def next_tick(conn, now):
    return _next_cycle(conn, now)[0]


def _seconds(start, end):
    return max(0, int((end - datetime.fromisoformat(start)).total_seconds()))


def snapshot(conn, now, *, data_dir=None, project_key=None):
    from ..run.controller import tz_of

    local = now.astimezone(tz_of(conn))
    if data_dir is None:
        filename = conn.execute("PRAGMA database_list").fetchone()["file"]
        data_dir = Path(filename).parent if filename else None
    token = work.write_token_status(data_dir) if data_dir is not None else "Missing"
    financials = spend(conn, local)
    daily, spent, count = financials
    slots = int(work.setting(conn, "agent_actions_per_tick"))
    upcoming, due = _next_cycle(conn, now)
    heartbeat_age = work.agent_service_age(conn, now)
    polled_at = work.setting(conn, "agent_service_polled_at")
    status = {
        **work.agent_model(conn), "write_token": token, "paused": work.agent_paused(conn), "actions_per_tick": slots,
        "daily_budget": daily, "claude_spend": spent, "action_count": count,
        "service_running": heartbeat_age is not None,
        "service_poll_age": _seconds(polled_at, now) if heartbeat_age is not None and polled_at else heartbeat_age,
        "service_error": work.setting(conn, "agent_service_error", ""),
        "next_tick": upcoming.isoformat() if upcoming else None,
        "tick_label": upcoming.strftime("%H:%M") if upcoming else "",
        "tick_display": (upcoming.strftime("%H:%M") if upcoming.date() == local.date()
                         else upcoming.strftime("%a %H:%M")) if upcoming else "Unscheduled",
    }
    sources = [dict(row) for row in conn.execute("""
        SELECT s.id, s.github_repo AS repository, p.key AS project_key, coalesce(a.mode, 'OFF') AS mode
        FROM source s JOIN project p ON p.id = s.project_id LEFT JOIN source_agent a ON a.source_id = s.id
        WHERE s.enabled AND p.state = 'ACTIVE' AND s.github_repo <> '' ORDER BY s.github_repo, p.key
    """)]
    visible = {item["id"]: dict(item, href=work.work_href(item)) for item in work._items(conn, None)
               if item["kind"] in ("PR", "ISSUE")}

    def in_scope(item):
        return not project_key or item["project_key"] == project_key

    working, recent = [], []
    active = set()
    scoped_ids = json.dumps([item["id"] for item in visible.values() if in_scope(item)])
    actions = conn.execute("""
        SELECT * FROM agent_action WHERE result IS NULL AND work_item_id IN (SELECT value FROM json_each(?))
        UNION ALL
        SELECT * FROM (
            SELECT * FROM agent_action WHERE result IS NOT NULL AND ended_at IS NOT NULL
              AND work_item_id IN (SELECT value FROM json_each(?))
            ORDER BY ended_at DESC, id DESC LIMIT 20
        )
        ORDER BY ended_at DESC NULLS FIRST, id DESC
    """, (json.dumps(list(visible)), scoped_ids))
    for row in actions:
        item = visible[row["work_item_id"]]
        running = row["result"] is None
        if running:
            active.add(item["id"])
        if not in_scope(item):
            continue
        entry = dict(row, item=item, kind_label=ACTION_WORDS[row["kind"]],
                     elapsed_seconds=_seconds(row["started_at"], datetime.fromisoformat(row["ended_at"]) if not running else now))
        if running:
            working.append(entry)
        else:
            entry.update(diff_href=f"/work/actions/{row['id']}/diff", log_href=f"/work/actions/{row['id']}/log")
            recent.append(entry)

    queued, held, off_counts = [], [], Counter()
    position = 0
    tick_position = 0
    in_cycle = lambda c: ("ISSUES" if c.item["kind"] == "ISSUE" else "PULLS") in due
    in_service = lambda c: status["service_running"] and c.item["kind"] == "PR"
    for candidate in sorted(candidates(conn, local, financials=financials), key=lambda c: (
            not in_service(c), not in_cycle(c) if not in_service(c) else False)):
        item = visible.get(candidate.item["id"])
        if not item or item["id"] in active:
            continue
        if candidate.item["mode"] == "OFF":
            off_counts[item["source_id"]] += 1
            continue
        entry = dict(item=item, kind=candidate.kind, kind_label=ACTION_WORDS[candidate.kind])
        reason = candidate.reason or ("Write token missing" if token == "Missing" else "")
        if candidate.take_slot and token != "Missing":
            position += 1
            tick_position += not in_service(candidate)
        if reason:
            if in_scope(item):
                entry.update(reason=reason, escalation_href=(
                    f"{item['href']}#escalation-{candidate.escalation_id}" if candidate.escalation_id else ""
                ))
                held.append(entry)
        else:
            if in_scope(item):
                entry.update(position=position, service=in_service(candidate),
                             next_tick=in_cycle(candidate) and tick_position <= slots)
                queued.append(entry)
    needs_you = [dict(escalation, item=item, href=f"{item['href']}#escalation-{escalation['id']}")
                 for item in visible.values() if in_scope(item) and item["github_state"] == "OPEN"
                 for escalation in work._open_escalations(conn, item["id"])]
    status["sources"] = [source for source in sources if in_scope(source)]
    off = [dict(source, count=off_counts[source["id"]]) for source in status["sources"] if source["mode"] == "OFF"]
    done, failed = conn.execute("""
        SELECT count(*) FILTER (WHERE result IN ('PUSHED', 'MERGED', 'NO_CHANGE')),
               count(*) FILTER (WHERE result = 'FAILED')
        FROM agent_action WHERE ended_at >= ? AND ended_at < ?
          AND work_item_id IN (SELECT value FROM json_each(?))
    """, (*day_bounds(local), scoped_ids)).fetchone()
    counts = dict(working=len(working), queued=len(queued), waiting=len({e["item"]["id"] for e in needs_you}),
                  done=done, failed=failed)
    return dict(working=working, queued=queued, held=held, off=off, status=status, recent=recent, needs_you=needs_you,
                counts=counts)
