"""Inputs for resolving an owner PR's merge conflict."""

from ...model import editor

TASK = "Resolve the listed conflicts from merging the base into the PR head. Preserve both sides' intent."


def inputs(tree, pr, conflicts, history):
    return dict(base=tree.item["base"], conflicts=sorted(conflicts), history=history,
                title=pr.get("title", ""), description=pr.get("body") or "", url=tree.item["url"])


def act(model, data, **options):
    return (model or editor.call)(TASK, data, **options)
