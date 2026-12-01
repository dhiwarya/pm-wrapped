"""State and turn from a fully observed item (Design §5-7)."""

from typing import NamedTuple

from ..rules.pulls import assess


class State(NamedTuple):
    state: str
    turn: str
    reviewer: str = ""


def controls(rows, *, paused=False):
    """The last pause and ownership decisions are independent of input dismissals."""
    item_paused = owner_takes = False
    dismissed = set()
    for row in rows:
        control = row["control"]
        if control in ("PAUSED", "RESUMED"):
            item_paused = control == "PAUSED"
        elif control in ("OWNER_TAKES", "HANDED_BACK"):
            owner_takes = control == "OWNER_TAKES"
        elif control == "DISMISS_INPUT":
            dismissed.add(str(row["note"]).strip())
    return {"paused": paused or item_paused, "owner_takes": owner_takes, "dismissed": dismissed}


def _action_turn(mode, control):
    return "AGENT" if mode in ("ASK", "AUTO") and not (control.get("paused") or control.get("owner_takes")) else "OWNER"


def merge_state(merge_status):
    return {"clean": "CLEAN", "dirty": "CONFLICT", "blocked": "BLOCKED", "behind": "BLOCKED",
            "unstable": "BLOCKED", "has_hooks": "BLOCKED"}.get(merge_status, "UNKNOWN")


def pr_state(pr, *, events=(), escalations=(), actions=(), reviews=(), control=None, mode="OFF"):
    control = control or {}
    if pr["state"] in ("MERGED", "CLOSED"):
        return State(pr["state"], "NOBODY")
    if any(e["state"] == "OPEN" for e in escalations):
        return State("NEEDS_YOU", "OWNER")
    if any(not a["ended_at"] and not a["result"] for a in actions):
        return State("AGENT_WORKING", "AGENT")
    turn = _action_turn(mode, control)
    if merge_state(pr["merge_status"]) == "CONFLICT":
        return State("CONFLICT", turn)
    dismissed = control.get("dismissed", ())
    if any(e["kind"] in ("REVIEW", "REVIEW_COMMENT", "COMMENT") and not e.get("handled_by_action_id")
           and str(e.get("id")) not in dismissed and e.get("github_id") not in dismissed for e in events):
        return State("NEW_INPUT", turn)
    if pr["checks_state"] == "FAILING":
        return State("CHECKS_FAILING", turn)
    if assess(pr).label == "Ready to merge":
        return State("READY_TO_MERGE", "OWNER")
    reviewers = sorted({r["reviewer_raw"] for r in reviews if r["state"] in ("PENDING", "CHANGES_REQUESTED")}, key=str.casefold)
    if reviewers or pr["review_state"] == "PENDING":
        return State("WAITING_REVIEW", "REVIEWER", reviewers[0] if reviewers else "")
    if pr["draft"]:
        return State("DRAFT", "OWNER")
    return State("IDLE", "NOBODY")


def issue_state(issue, *, escalations=(), closing_pr=None, in_work=False, not_for_agent=False, control=None, mode="OFF"):
    control = control or {}
    if issue["state"].upper() == "CLOSED":
        return State("CLOSED", "NOBODY")
    if any(e["state"] == "OPEN" for e in escalations):
        return State("NEEDS_YOU", "OWNER")
    if closing_pr is not None:
        return State("PR_OPEN", closing_pr.turn, closing_pr.reviewer)
    if control.get("owner_takes") or not_for_agent:
        return State("NOT_FOR_AGENT", "OWNER")
    if in_work:
        return State("IN_WORK", "OWNER" if control.get("paused") else "AGENT")
    return State("NEW", _action_turn(mode, control))
