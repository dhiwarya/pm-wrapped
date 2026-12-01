"""Inputs for applying a batch of review feedback to an owner PR."""

from ...adapters import object_list
from ...model import editor

TASK = "Apply the trusted review input within this PR's scope. Account for every input."


def inputs(tree, payload, events):
    comments = {f"review_comments:{comment['id']}": comment for comment in object_list(payload.get("review_comments"))}
    events = [dict(event=str(e["id"]), author=e["actor_raw"], kind=e["kind"], body=e["body"],
                   path=e["path"], line=e["line"], url=e["url"],
                   in_reply_to=comments.get(e["github_id"], {}).get("in_reply_to_id"))
              for e in events]
    return dict(events=events, diff=tree.pr_diff(), title=payload["pr"].get("title", ""),
                description=payload["pr"].get("body") or "")


def act(model, data, **options):
    return (model or editor.call)(TASK, data, **options)
