"""Inputs for applying a batch of review feedback to an owner PR."""

from ...adapters import object_list
from ...model import editor

TASK = "Apply the trusted review input within this PR's scope. Account for every input."


def event_inputs(payload, events):
    comments = {f"review_comments:{comment['id']}": comment for comment in object_list(payload.get("review_comments"))}
    return [dict(event=str(e["id"]), author=e["actor_raw"], kind=e["kind"], body=e["body"],
                 path=e["path"], line=e["line"], url=e["url"],
                 in_reply_to=comments.get(e["github_id"], {}).get("in_reply_to_id"),
                 **(dict(doubt_questions=e["doubt_questions"], owner_answer=e["owner_answer"])
                    if e.get("doubt_questions") else {}))
            for e in events]


def inputs(tree, payload, events):
    return dict(events=event_inputs(payload, events), diff=tree.pr_diff(), title=payload["pr"].get("title", ""),
                description=payload["pr"].get("body") or "")


def act(model, data, **options):
    return (model or editor.call)(TASK, data, **options)
