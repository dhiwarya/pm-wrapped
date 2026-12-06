"""Answer an owner message about the PR and its work tree."""

import json

from ...data import work
from ...model import editor
from .. import decide
from . import review

TASK = (
    "You are the owner's assistant on this pull request. Answer the owner's latest message. "
    "When the owner asks for a change, make it in this work tree; otherwise change nothing."
)
REPORT = (
    "Use latest_owner_message as the owner's request. Read the conversation for context. "
    "Pending review events, escalation questions, and prior actions are background only. "
    "Write the answer in reply, using Markdown where helpful. Report CHANGED with a short commit summary "
    "when you made a change, or NO_CHANGE otherwise. Keep the conversation out of the commit summary. "
    "Leave inputs, conflicts, and doubts empty."
)


def inputs(tree, payload, conn, item, message, owner_text, action_id):
    item_id = item["id"]
    owners, _ = work.owner_logins(conn, item["project_id"])
    control = work.agent_control(conn, item)
    details = json.loads(item["details"])
    events = decide.pending_inputs(work.agent_events(conn, item), owners=owners, dismissed=control["dismissed"],
                                   deleted=details.get("deleted_inputs", ()))
    data = review.inputs(tree, payload, events)
    cutoff = message["id"] if message else None
    history = conn.execute("""
        SELECT role, body FROM work_chat WHERE work_item_id = ? AND (? IS NULL OR role = 'AGENT' OR id <= ?)
        ORDER BY id DESC LIMIT 30
    """, (item_id, cutoff, cutoff)).fetchall()
    actions = conn.execute("""
        SELECT kind, result, summary FROM agent_action WHERE work_item_id = ? AND id < ?
        ORDER BY id DESC LIMIT 10
    """, (item_id, action_id)).fetchall()
    questions = []
    for row in work._open_escalations(conn, item_id):
        questions.append(row["question"])
        questions.extend(case["question"] for case in json.loads(row["context"]).get("cases", ()) if case.get("question"))
    data.update(conversation=[dict(row) for row in reversed(history)],
                latest_owner_message=owner_text or message["body"],
                escalations=questions,
                recent_actions=[dict(row) for row in actions])
    return data


def act(model, data, **options):
    if model is not None:
        return model(TASK, data, **options)
    return editor.call(f"{TASK}\n{REPORT}", data, chat=True, **options)
