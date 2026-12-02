"""Resolve evidence links to the subjects cited in a snapshot."""

from ..adapters.wbs import base_key


def task_matches_link(kind, value, key):
    if kind == "TASK":
        return key == value or (base_key(key) == value and base_key(value) == value)
    return kind == "TASK_PREFIX" and key.startswith(value)


def pr_subject(source_id, number):
    return "PR", f"{source_id}#{number}"


def pr_matches_link(kind, value, pr):
    if kind == "PR_SEARCH":
        return value.casefold() in pr["title"].casefold()
    repo, _, number = value.rpartition("#")
    url = pr["src_url"] if "src_url" in pr.keys() else ""
    repo = repo.removeprefix("https://github.com/").strip("/")
    return str(pr["number"]) == number and (not repo or f"/{repo}/pull/" in (url or ""))


def evidence_subjects(links, tasks, prs, gate_key=None):
    subjects = set()
    if gate_key:
        subjects.add(("GATE", gate_key))
        subjects.update(("TASK", t["key"]) for t in tasks if gate_key in (t["gate_key"] or "").split(";"))
    for link in links:
        kind, value = link["kind"], link["value"].strip()
        if kind in ("TASK", "UNIT"):
            subjects.add((kind, value))
        if kind in ("TASK", "TASK_PREFIX"):
            subjects.update(("TASK", t["key"]) for t in tasks if task_matches_link(kind, value, t["key"]))
        elif kind in ("PR", "PR_SEARCH"):
            for pr in prs:
                if pr_matches_link(kind, value, pr):
                    subjects.add(pr_subject(pr["src_source_id"], pr["number"]))
    subjects.update({("TASK", base_key(key)) for kind, key in subjects if kind == "TASK"})
    for pr in prs:
        if ("UNIT", pr["unit"]) in subjects or any(("TASK", key.strip()) in subjects for key in pr["task_keys"].split(";")):
            subjects.add(pr_subject(pr["src_source_id"], pr["number"]))
    return subjects
