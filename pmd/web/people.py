"""The People view combines current repository facts with hand-entered tasks."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from ..data import hand, views
from ..rules.gates import FINISHED_TASK
from ..rules.workdays import is_working_day, working_days_between
from . import present


def merge_review(conn, keep_id, remove_id):
    preview = hand.merge_preview(conn, keep_id, remove_id)
    selected = {p["id"]: dict(p, aliases=[]) for p in hand.people_with_projects(conn) if p["id"] in (keep_id, remove_id)}
    for row in conn.execute("SELECT person_id, kind, value FROM person_alias WHERE person_id IN (?, ?) "
                            "ORDER BY kind, value COLLATE NOCASE, id", (keep_id, remove_id)):
        selected[row["person_id"]]["aliases"].append(row)
    return {"kept": selected.get(keep_id), "removed": selected.get(remove_id),
            "preview": preview if isinstance(preview, dict) else None,
            "merge_error": preview if isinstance(preview, str) else ""}


def _due_through(day, holidays):
    count = 0
    while count < 5:
        day += timedelta(days=1)
        count += is_working_day(day, holidays)
    return day


def _started(stamp, fallback, tz):
    for candidate in (stamp, fallback):
        if candidate:
            try:
                return present.local_stamp(candidate, tz).date()
            except ValueError:
                continue
    return None


def build(conn, now: datetime, scope=None):
    snapshot = views.current_snapshot(conn)
    snap_id = snapshot["id"] if snapshot else None
    day, tz = present.today(conn, now), present.zone(conn)
    repos = present.repos_of(conn)
    people = hand.people_with_projects(conn)
    threshold = int(hand.get_setting(conn, "review_wait_days", "2") or "2")
    by_name = {p["display_name"].strip().casefold(): p["id"] for p in people}
    aliases = {(r["kind"], r["value"].strip().casefold()): r["person_id"] for r in conn.execute("SELECT * FROM person_alias")}
    cards = {p["id"]: {"id": p["id"], "name": p["display_name"], "github_login": p["github_login"],
                       "projects": [], "colour": hand.COLOURS[index % len(hand.COLOURS)],
                       "reviews": [], "prs": [], "in_work": [], "late": [], "due": []}
             for index, p in enumerate(people)}

    for row in conn.execute("SELECT pp.person_id, p.key FROM project_person pp JOIN project p ON p.id = pp.project_id "
                            "WHERE p.state <> 'ARCHIVED' ORDER BY p.key"):
        if scope is None or row["key"] == scope["key"]:
            cards[row["person_id"]]["projects"].append(row["key"])

    def person(kind, raw, stored):
        name = raw.strip().casefold()
        return aliases.get((kind, name), by_name.get(name, stored))

    review_groups = views.pull_reviews(conn, snap_id)
    for project in [scope] if scope else hand.list_projects(conn):
        pid = project["id"]
        holidays = hand.holiday_dates(conn, pid)
        horizon = _due_through(day, holidays)
        pulls = {(r["source_id"], r["number"]): r for r in views.snapshot_rows(conn, "pr_state", snap_id, pid) if r["state"] == "OPEN"}
        for pr in pulls.values():
            author = person("GITHUB", pr["author_raw"], pr["author_person_id"])
            if author in cards:
                cards[author]["prs"].append({"project": project["key"], "title": pr["title"], "src": present.citation(pr, repos, "pr"),
                                             "pr": pr, "reviews": review_groups.get((pid, pr["source_id"], pr["number"]), []),
                                             "carried": pr["carried_over"]})
        for review in views.snapshot_rows(conn, "review_state", snap_id, pid):
            pr = pulls.get((review["source_id"], review["pr_number"]))
            if review["state"] != "PENDING" or pr is None:
                continue
            reviewer = person("GITHUB", review["reviewer_raw"], review["reviewer_person_id"])
            if reviewer in cards:
                started = _started(review["requested_at"], pr["created_at"], tz)
                cards[reviewer]["reviews"].append({"project": project["key"], "title": pr["title"], "started": started,
                                                    "pr": pr, "reviews": review_groups.get((pid, pr["source_id"], pr["number"]), []),
                                                    "pr_url": present.src_link(pr, repos)["url"],
                                                    "age": working_days_between(started, day, holidays) if started else None,
                                                    "src": present.citation(review, repos, "review"), "carried": review["carried_over"]})
        for task in present.project_tasks(conn, project, day, include_hand=True):
            row = task["row"]
            owner = row["owner_person_id"] if task["origin"] == "HAND" else person("WBS", task["owner"], row["owner_person_id"])
            if owner not in cards or row["status"] in FINISHED_TASK:
                continue
            src = present.hand_task_citation(project["key"], row) if task["origin"] == "HAND" else present.citation(row, repos, "task")
            entry = {"project": project["key"], "title": f"{row['key']} · {row['title']}", "src": src,
                     "finish": row["finish"], "carried": task["origin"] == "WBS" and row["carried_over"],
                     "late": task["late"]}
            if row["status"] == "IN_PROGRESS":
                cards[owner]["in_work"].append(entry)
            if entry["late"]:
                cards[owner]["late"].append(entry)
            if row["finish"] and day.isoformat() < row["finish"] <= horizon.isoformat():
                cards[owner]["due"].append(entry)

    for card in cards.values():
        card["reviews"].sort(key=lambda r: (-(r["age"] if r["age"] is not None else -1), r["started"] or date.max, r["title"]))
        card["overdue"] = sum(r["age"] is not None and r["age"] >= threshold for r in card["reviews"])
        card["late"].sort(key=lambda t: (-t["late"], t["title"]))
        card["due"].sort(key=lambda t: (t["finish"], t["title"]))
    unmatched = views.unmatched_names(conn, snap_id)
    if scope:
        cards = {pid: card for pid, card in cards.items() if any(card[field] for field in
                 ("projects", "reviews", "prs", "in_work", "late", "due"))}
        unmatched = [dict(row, projects=scope["key"]) for row in unmatched if scope["key"] in row["projects"].split(",")]
    return {"cards": sorted(cards.values(), key=lambda c: (-len(c["reviews"]), c["name"].casefold())),
            "people": people, "unmatched": unmatched}
