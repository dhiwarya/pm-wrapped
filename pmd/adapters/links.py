"""Read link evidence from saved GitHub answers and verified prose facts."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from itertools import combinations

from . import Result, object_list, object_ref
from .github import branch_pattern_regex, unit_of_branch

REPO = r"[\w.-]+/[\w.-]+"
REFERENCE = re.compile(
    rf"https://github\.com/(?P<url_repo>{REPO})/(?P<url_kind>issues|pull)/(?P<url_number>\d+)\b"
    rf"|(?<![\w/#])(?:(?P<repo>{REPO}))?#(?P<number>\d+)\b", re.I,
)
CLOSING = re.compile(r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s*:?\s*$", re.I)
DEPENDENCY = re.compile(r"\b(?:depends on|blocked by|requires|after)\s*:?\s*$", re.I)
SOURCE_COLUMNS = ("src_source_id", "src_commit", "src_path", "src_line_from", "src_line_to",
                  "src_object", "src_number", "src_url")


def endpoints(link):
    start = link["from_source_id"], link["from_kind"], link["from_number"]
    if link["to_source_id"] is not None:
        return start, (link["to_source_id"], link["to_kind"], link["to_number"])
    outside = None, "OUTSIDE", link["to_url"].lower()
    # For an incoming close, the observed issue is the stored anchor and the
    # outside PR is the URL-only end. CLOSES always points toward the issue.
    if link["kind"] == "CLOSES" and link["from_kind"] == "ISSUE":
        return outside, start
    return start, outside


def identity(link):
    return (link["kind"], *endpoints(link))


def references(text, repository):
    for match in REFERENCE.finditer(text):
        if match["url_repo"]:
            kind = "PR" if match["url_kind"].lower() == "pull" else "ISSUE"
            yield match, (match["url_repo"].lower(), kind, int(match["url_number"]))
        else:
            yield match, ((match["repo"] or repository).lower(), None, int(match["number"]))


def item_url(repo, kind, number):
    return f"https://github.com/{repo}/{'pull' if kind == 'PR' else 'issues'}/{number}"


def _object_target(raw, repository):
    url = raw.get("html_url") or (raw.get("pull_request") or {}).get("html_url") or ""
    match = REFERENCE.match(url)
    if match:
        return next(references(url, repository))[1]
    api_repo = (raw.get("repository_url") or "").removeprefix("https://api.github.com/repos/")
    if raw.get("number") and (not api_repo or re.fullmatch(REPO, api_repo)):
        return ((api_repo or repository).lower(), "PR" if "pull_request" in raw else "ISSUE", raw["number"])
    return None


def _timeline_target(event, repository):
    target = (event.get("source") or {}).get("issue") or event.get("issue") or event.get("pull_request") or event.get("subject")
    if isinstance(target, dict):
        return _object_target(target, repository)
    for name in ("subject_url", "source_url"):
        url = event.get(name) or ""
        if REFERENCE.match(url):
            return next(references(url, repository))[1]
        match = re.fullmatch(rf"https://api\.github\.com/repos/({REPO})/(pulls|issues)/(\d+)", url, re.I)
        if match:
            return (match[1].lower(), "PR" if match[2] == "pulls" else "ISSUE", int(match[3]))
    return None


def _task_unit(item, project):
    row = item["row"]
    if item["kind"] == "PR":
        return set(filter(None, row["task_keys"].split(";"))), {row["unit"]} - {""}
    raw = item["payload"]
    text = f"{raw.get('title') or ''}\n{raw.get('body') or ''}"
    pattern = project["task_key_pattern"]
    try:
        tasks = {m if isinstance(m, str) else m[0] for m in re.findall(pattern, text)} if pattern else set()
    except re.error:
        tasks = set()  # Already reported by the GitHub adapter.
    patterns = branch_pattern_regex(project["branch_unit_pattern"])
    units = {unit_of_branch(word, patterns) for word in re.findall(r"[\w./-]+", text) if "/" in word}
    return tasks - {""}, units - {""}


def extract(items, sources, projects, facts=()):
    """Items are keyed by (source id, kind, number) with typed rows and saved payloads."""
    result = Result()
    repositories = defaultdict(list)
    for sid, source in sorted(sources.items()):
        repositories[source["github_repo"].lower()].append(sid)
    known = defaultdict(list)
    for sid, kind, number in sorted(items):
        known[(sid, number)].append(kind)
    found = {}
    missing = set()

    def resolve(target, project_id, fallback, ref):
        repository, kind, number = target
        candidates = sorted(repositories[repository], key=lambda sid: (sources[sid]["project_id"] != project_id, sid))
        if not candidates:
            return (None, None, None, item_url(repository, kind or fallback, number))
        sid = next((sid for sid in candidates if (kind in known[sid, number] if kind else known[sid, number])),
                   candidates[0])
        kind = kind or next(iter(known[sid, number]), fallback)
        if (sid, kind, number) not in items and (sid, kind, number) not in missing:
            missing.add((sid, kind, number))
            result.problem("links", ref.get("src_url") or ref.get("src_path") or "",
                           f"Reference to {repository}#{number} was not found in the saved answers")
        return (sid, kind, number, item_url(repository, kind, number))

    def add(start, kind, end, ref, *, quote="", read_by="PROGRAM"):
        if start == end[:3] or not (ref.get("src_url") or ref.get("src_path")):
            return
        row = {"kind": kind, "from_source_id": start[0], "from_kind": start[1], "from_number": start[2],
               "to_source_id": end[0], "to_kind": end[1], "to_number": end[2], "to_url": end[3],
               "quote": quote, "read_by": read_by, **{key: ref.get(key) for key in SOURCE_COLUMNS}}
        found.setdefault(identity(row), row)

    def cite(key, url=""):
        row = items[key]["row"]
        url = url or row["src_url"] or item_url(sources[key[0]]["github_repo"], key[1], key[2])
        return object_ref(*key, url)

    def texts(key, text, ref, *, pr_body=False, body=False):
        repo = sources[key[0]]["github_repo"]
        for match, target in references(text, repo):
            prefix = text[text.rfind("\n", 0, match.start()) + 1:match.start()]
            kind = "CLOSES" if pr_body and CLOSING.search(prefix) and target[1] != "PR" else (
                "DEPENDS_ON" if body and DEPENDENCY.search(prefix) else "REFERENCES")
            end = resolve(target, items[key]["row"]["project_id"], "ISSUE", ref)
            add(key, "REFERENCES" if kind == "CLOSES" and end[1] == "PR" else kind, end, ref)

    branches = defaultdict(list)
    groups = defaultdict(list)
    connections = {}
    for key, item in sorted(items.items()):
        sid, kind, _ = key
        pid = item["row"]["project_id"]
        repo = sources[sid]["github_repo"]
        payload = item["payload"]
        raw = payload["pr"] if kind == "PR" else payload
        ref = cite(key)
        texts(key, raw.get("body") or "", ref, pr_body=kind == "PR", body=True)
        for field in ("comments", "review_comments", "reviews"):
            for comment in object_list(payload.get(field)):
                texts(key, comment.get("body") or "", cite(key, comment.get("html_url") or ""))
        for event in sorted(payload.get("timeline", ()), key=lambda e: (e.get("created_at") or "", e.get("id") or 0)):
            event_kind = event.get("event")
            if event_kind not in ("connected", "disconnected", "cross-referenced"):
                continue
            target = _timeline_target(event, repo)
            if target is None:
                continue
            event_ref = cite(key, event.get("html_url") or event.get("url") or "")
            end = resolve(target, pid, "PR" if event_kind != "cross-referenced" else "ISSUE", event_ref)
            if event_kind == "cross-referenced":
                if end[0] is not None:
                    add(end[:3], "REFERENCES", (*key, ref["src_url"]), event_ref)
                else:
                    add(key, "REFERENCES", end, event_ref)
                continue
            if kind == "ISSUE" and end[1] == "PR":
                pair, destination = (end[:3], key), (*key, ref["src_url"])
            elif kind == "ISSUE" and end[0] is None and target[1] == "PR":
                pair, destination = (key, end), end
            elif kind == "PR" and end[1] in (None, "ISSUE"):
                pair, destination = (key, end[:3] if end[0] is not None else end), end
            else:
                continue
            order = event.get("created_at") or "", event.get("id") or 0, event_kind == "disconnected"
            if pair not in connections or order >= connections[pair][0]:
                connections[pair] = (order, event_kind, destination, event_ref)
        for child in payload.get("sub_issues", ()):
            target = _object_target(child, repo)
            if target:
                add(key, "PARENT_OF", resolve(target, pid, "ISSUE", ref),
                    cite(key, child.get("html_url") or ""))
        row = item["row"]
        if kind == "PR" and row["state"] == "OPEN" and row["head"]:
            head_repo = ((raw.get("head") or {}).get("repo") or {}).get("full_name", repo)
            if head_repo.lower() == repo.lower():
                branches[repo.lower(), row["head"]].append(key)
        tasks, units = _task_unit(item, projects[pid])
        for group_kind, values in (("SAME_TASK", tasks), ("SAME_UNIT", units)):
            for value in values:
                groups[pid, group_kind, value].append(key)

    for (start, _), (_, event_kind, end, ref) in connections.items():
        if event_kind == "connected":
            add(start, "CLOSES", end, ref)
    for key, item in sorted(items.items()):
        row = item["row"]
        if key[1] != "PR" or row["state"] != "OPEN" or not row["base"]:
            continue
        repo = sources[key[0]]["github_repo"].lower()
        for other in branches[repo, row["base"]]:
            if other[0] == key[0]:
                add(key, "STACKED_ON", (*other, cite(other)["src_url"]), cite(key))
    for (_, kind, _), keys in sorted(groups.items()):
        for start, end in combinations(keys, 2):
            add(start, kind, (*end, cite(end)["src_url"]), cite(start))

    for fact in facts:
        if fact["kind"] != "link.stated" or fact["read_by"] != "MODEL" or not fact["quote"]:
            continue
        source, _, number = fact["subject_key"].partition("#")
        if not (source.isdecimal() and number.isdecimal()):
            continue
        key = int(source), fact["subject_type"].upper(), int(number)
        if key not in items:
            continue
        value = json.loads(fact["value"])
        for _, target in references(value.get("text") or "", sources[key[0]]["github_repo"]):
            add(key, "DEPENDS_ON", resolve(target, fact["project_id"], "ISSUE", fact),
                fact, quote=fact["quote"], read_by="MODEL")

    strong = {frozenset(endpoints(row)) for row in found.values() if row["kind"] != "REFERENCES"}
    for row in found.values():
        if row["kind"] != "REFERENCES" or frozenset(endpoints(row)) not in strong:
            result.add("link", row)
    return result
