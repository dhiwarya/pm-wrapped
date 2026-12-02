"""Display values shared by the initial render and live activity polling."""

from ..data import views
from ..rules.schedule import FEED_LABELS
from . import present


def duration(seconds):
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds // 60 % 60} min"


def reading_work(run):
    return run["feed"] in ("PULLS", "ISSUES") or run["feed"] == "TICK" and run["trigger"] == "HAND"


def count_text(label, done, total):
    if done is None:
        return ""
    if total is not None:
        return f"{done} of {total}"
    if done and label.split(" · ")[-1].startswith("Listing "):
        return f"{done} {'page' if done == 1 else 'pages'}"
    return ""


def payload(conn, now, *, agent=None, **options):
    data = views.activity(conn, now, **options)
    for run in data["running"]:
        run["href"] = (f"/p/{run['scope']}/onboarding/{run['id']}" if run["kind"] == "onboarding"
                       else f"/runs/{run['id']}")
        label = run["step"].split(" · ")[-1]
        run["short_step"] = {
            "Listing pull requests": "Listing PRs", "Reading pull requests": "Pull requests",
            "Reading issues": "Issues", "Fetching repositories": "Fetching repos",
            "Reading documents and WBS": "Documents and WBS", "Reading with the model": "Model reading",
            "Assessing gate health": "Gate health",
        }.get(label, label)
        run["count"] = count_text(run["step"], run["done"], run["total"])
        run["elapsed"] = duration(run["elapsed_seconds"]) + " elapsed"
        left = run["seconds_left"]
        run["estimate"] = "" if left is None else f"about {max(1, (left + 30) // 60)} min left" if left >= 60 else "under 1 min left"
    if detail := data.get("detail"):
        feeds = {FEED_LABELS[feed.lower()]: row for feed, row in data.pop("detail_feeds", {}).items()}
        for step in detail["steps"]:
            step["duration"] = present.run_duration(step) if step["started_at"] else ""
            if child := feeds.get(step["label"]):
                step["href"] = f"/runs/{child['id']}"
                if step["state"] == "RUNNING":
                    step["done"], step["total"] = child["progress_done"], child["progress_total"]
            done, total = step["done"], step["total"]
            step["percent"] = views.progress_percent(done, total)
            step["count"] = count_text(step["label"], done, total)
    if agent is not None:
        data["agent_count"] = len(agent["working"]) + len(agent["queued"])
        for action in agent["working"]:
            item = action["item"]
            ref = present.work_ref(item["repository"], item["number"])
            label = f"Agent · {ref} · {action['step'] or action['kind_label']}"
            data["running"].append(dict(
                kind="agent", id=action["id"], parent_run_id=None, feed="AGENT", trigger="",
                scope=item["project_key"], href="/work/agent", step=label, short_step=label,
                count="", elapsed=duration(action["elapsed_seconds"]) + " elapsed", estimate="", percent=None,
                item_id=item["id"], provider=action["provider"], model=action["model"],
            ))
    return data
