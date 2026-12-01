"""The issue planning prompt and the plan shown to its owner."""

import re
from pathlib import PurePosixPath

from ...model import editor
from .. import decide

TASK = "Plan a solution for the assigned issue. List exact repository-relative files, steps, how to check, and size S, M or L."


def act(model, inputs, **kwargs):
    if model is not None:
        return model(TASK, inputs, **kwargs)
    return editor.call(TASK, inputs, read_only=True, **kwargs)


def display(plan):
    steps = "\n".join(f"- {step}" for step in plan.steps)
    files = "\n".join(f"- {path}" for path in plan.files)
    return f"Steps\n{steps}\n\nFiles\n{files}\n\nCheck\n{plan.check}\n\nSize\n{plan.size}"


def edit(plan, text):
    if not text or text == display(plan):
        return plan
    if text.startswith("Steps\n"):
        match = re.fullmatch(r"Steps\n(.+?)\n\nFiles\n(.+?)\n\nCheck\n(.+?)\n\nSize\n([SML])", text, re.S)
        if not match:
            raise ValueError("Keep the Steps, Files, Check and Size sections when editing the plan.")
        steps, files, check, size = match.groups()
        return editor.Plan(steps=[line.removeprefix("- ") for line in steps.splitlines()],
                           files=[line.removeprefix("- ") for line in files.splitlines()], check=check, size=size)
    return plan.model_copy(update={"steps": [text]})


def rule(plan, item):
    if any(not part.strip() for part in [*plan.steps, plan.check]):
        return "The plan needs steps and a check."
    if any(not path.strip() or path != str(PurePosixPath(path)) or path.startswith("/") or "\\" in path
           or path == "." or ".." in PurePosixPath(path).parts or any(ord(ch) < 32 for ch in path)
           for path in plan.files):
        return "The plan must list exact, repository-relative file paths."
    if protected := decide.protected_paths(plan.files, item):
        return "The plan includes protected paths: " + ", ".join(protected)
    if plan.size == "L" or len(set(plan.files)) > item["max_files"]:
        return "The plan exceeds the issue size or changed-file limit."
    return ""
