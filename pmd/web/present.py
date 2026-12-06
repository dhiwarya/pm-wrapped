"""Turns hand data and the current snapshot into what the templates show (Design §6, §6-9).

Pure reads: no writes. Run tables are read through ``data.views``.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from html import escape, unescape
from itertools import groupby
from urllib.parse import quote as url_quote
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..adapters.aidlc import STAGES
from ..adapters.links import endpoints, item_url
from ..data import hand, views, work
from ..graph.layout import render_svg
from ..rules.changes import highlights
from ..adapters.wbs import is_wbs_path
from ..rules.pulls import assess
from ..rules.gates import need_call_count, split_next_gate, task_days_late
from ..rules.workdays import working_days_left, working_days_past
from ..work import queue
from ..work.state import controls

# Design §6-9 R-V2: icon + word for every status, and the tile colour of the value.
STATUS = {
    "ON_TRACK": {"cls": "good", "icon": "✓", "word": "On track", "tile": "t-mint"},
    "AT_RISK": {"cls": "warn", "icon": "▲", "word": "At risk", "tile": "t-butter"},
    "LATE": {"cls": "crit", "icon": "✕", "word": "Late", "tile": "t-red"},
    "UNKNOWN": {"cls": "unk", "icon": "?", "word": "Unknown", "tile": "t-night"},
}
RUN_RESULT = {
    "OK": {"cls": "good", "icon": "✓", "word": "OK"},
    "PARTIAL": {"cls": "warn", "icon": "▲", "word": "PARTIAL"},
    "FAILED": {"cls": "crit", "icon": "✕", "word": "FAILED"},
    "RUNNING": {"cls": "unk", "icon": "…", "word": "RUNNING"},
    "SKIPPED": {"cls": "unk", "icon": "–", "word": "SKIPPED"},
    "NONE": {"cls": "unk", "icon": "?", "word": "No run yet"},
}
OUTCOME = {
    "PASS": {"cls": "good", "icon": "✓", "word": "Pass"},
    "CONDITIONAL_PASS": {"cls": "warn", "icon": "◐", "word": "Conditional pass"},
    "REWORK": {"cls": "crit", "icon": "↺", "word": "Rework required"},
}
# R-V3: symbol + word for evidence states. WAIVED is a hand state outside the bar.
ITEM_STATE = {
    "MET": {"icon": "●", "word": "MET", "o": "o1"},
    "CANDIDATE": {"icon": "◕", "word": "CANDIDATE", "o": "o2"},
    "IN_PROGRESS": {"icon": "◑", "word": "IN PROGRESS", "o": "o3"},
    "NOT_STARTED": {"icon": "○", "word": "NOT STARTED", "o": "o4"},
    "WAIVED": {"icon": "⊘", "word": "WAIVED", "o": ""},
}
TASK_STATUS_WORD = {"NOT_STARTED": "Not started", "IN_PROGRESS": "In progress", "DONE": "Done", "BLOCKED": "Blocked", "DEFERRED": "Deferred", "": "Unknown"}
TASK_STATUS = {key: {"word": TASK_STATUS_WORD[key], "icon": icon, "cls": cls} for key, icon, cls in (
    ("NOT_STARTED", "○", "unk"), ("IN_PROGRESS", "⟳", "work"), ("DONE", "✓", "good"),
    ("BLOCKED", "✕", "crit"), ("DEFERRED", "◌", "unk"), ("", "?", "unk"),
)}
BLOCKER_WORD = {"REVIEW_WAITING": "Review waiting", "CHANGES_REQUESTED": "Changes requested", "CHECK_FAILING": "Checks failing",
                "TASK_LATE": "Task late", "DEPENDENCY_LATE": "Waits on a late task", "UNIT_BLOCKED": "Unit blocked", "STATED": "Stated"}
KIND_WORD = {"PROJECT": "Project", "GATE": "Gates", "EVIDENCE": "Evidence", "WBS": "WBS file", "DASHBOARD_FILE": "Dashboard file",
             "PATTERN": "Patterns", "PERSON": "People", "HOLIDAY": "Holidays"}
LINK_WORD = {"TASK": "task", "TASK_PREFIX": "tasks starting with", "UNIT": "unit", "PR": "PR", "PR_SEARCH": "PR title contains"}
COLOUR_TILE = {"VIOLET": "t-violet", "BLUE": "t-blue", "TANGERINE": "t-tangerine", "PINK": "t-pink", "LIME": "t-teal"}
COLOUR_WORD = {"VIOLET": "Indigo", "BLUE": "Blue", "TANGERINE": "Orange", "PINK": "Pink", "LIME": "Teal"}
FEED_INFO = {
    "pulls": ("Pull requests", "Open PRs, reviews, comments, checks and merge state"),
    "issues": ("Issues", "Assigned and changed issues, comments and sub-issues"),
    "docs": ("Repository and docs", "Repository files, dated notes and WBS"),
    "prose": ("Prose reading", "New notes, changed documents and GitHub text"),
    "health": ("Gate health", "The newest rows of every feed for gate health judgments"),
    "digest": ("Digest", "Changes since the last digest and the daily snapshot"),
}
PULL_STATUS = {
    "Needs attention": {"cls": "need", "icon": "⚑", "word": "Needs you"},
    "Ready to merge": {"cls": "good", "icon": "✓", "word": "Ready to merge"},
    "Waiting": {"cls": "unk", "icon": "⧗", "word": "Waiting"},
    "Draft": {"cls": "unk", "icon": "◌", "word": "Draft"},
    "Unverified": {"cls": "unk", "icon": "?", "word": "Unverified"},
}


# ---------------------------------------------------------------- time

def zone(conn: sqlite3.Connection):
    name = hand.get_setting(conn, "time_zone")
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return None  # host local time


def today(conn: sqlite3.Connection, now: datetime) -> date:
    tz = zone(conn)
    return (now.astimezone(tz) if tz else now.astimezone()).date()


def local_stamp(stamp: str, tz) -> datetime:
    """A stored UTC time (``2026-11-25T01:02:03Z``) in the user's time zone."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return moment.astimezone(tz) if tz else moment.astimezone()


def short_date(iso: str) -> str:
    d = date.fromisoformat(iso[:10])
    return f"{d:%a} {d.day} {d:%b}"


def long_date(iso: str | date) -> str:
    d = iso if isinstance(iso, date) else date.fromisoformat(iso)
    return f"{d:%A} {d.day} {d:%B}"


def full_date(d: date) -> str:
    return f"{d:%A} {d.day} {d:%B} {d.year}"


def plural(n: int, word: str) -> str:
    return f"{word}" if n == 1 else f"{word}s"


def when_text(stamp: str | None, tz, now: datetime) -> str:
    if not stamp:
        return ""
    moment = local_stamp(stamp, tz)
    local_now = now.astimezone(tz) if tz else now.astimezone()
    if moment.date() == local_now.date():
        return f"today {moment:%H:%M}"
    return f"{moment:%a} {moment.day} {moment:%b}, {moment:%H:%M}"


def run_duration(run) -> str:
    if not run["ended_at"]:
        return ""
    start = datetime.fromisoformat(run["started_at"])
    end = datetime.fromisoformat(run["ended_at"])
    secs = int((end - start).total_seconds())
    if secs < 60:
        return f"{secs} s"
    if secs < 3600:
        return f"{secs // 60} min {secs % 60} s"
    if secs < 86400:
        return f"{secs // 3600} h {secs // 60 % 60} min"
    return f"{secs // 86400} d {secs // 3600 % 24} h"


# ---------------------------------------------------------------- sources (P-3)

def src_link(row, repos: dict[int, str]) -> dict:
    """Where a row was read: a link when the source is on GitHub, else a plain label."""
    keys = row.keys()
    url = row["src_url"] if "src_url" in keys else None
    path = row["src_path"] if "src_path" in keys else None
    line = row["src_line_from"] if "src_line_from" in keys else None
    line_to = row["src_line_to"] if "src_line_to" in keys else None
    commit = row["src_commit"] if "src_commit" in keys else ""
    if url:
        label = f"{row['src_object']} {row['src_number']}" if "src_object" in keys and row["src_object"] else "source"
        return {"url": url if url.startswith("https://") else "", "label": label}
    if not path:
        return {"url": "", "label": ""}
    label = path + (f":{line}" if line else "")
    repo = repos.get(row["src_source_id"]) if "src_source_id" in keys else None
    if repo and commit and not path.startswith("("):
        anchor = f"#L{line}" + (f"-L{line_to}" if line_to and line_to != line else "") if line else ""
        return {"url": f"https://github.com/{repo}/blob/{commit}/{url_quote(path)}{anchor}", "label": label}
    return {"url": "", "label": label + (f" @ {commit[:7]}" if commit else "")}


def repos_of(conn: sqlite3.Connection) -> dict[int, str]:
    return {r["id"]: r["github_repo"] for r in conn.execute("SELECT id, github_repo FROM source WHERE github_repo <> ''")}


def citation(row, repos, kind):
    src = src_link(row, repos)
    if not src["url"] and src["label"]:
        path = f"/facts/{row['id']}" if kind == "fact" else f"/sources/{kind}/{row['id']}"
        src["url"] = f"{path}?snapshot={row['snapshot_id']}"
    return src


def hand_task_citation(project_key, row):
    return {"url": f"/p/{project_key}?tab=tasks#task-{row['id']}", "label": f"Hand task {row['key']}"}


# ---------------------------------------------------------------- header and stale banner (Design §7-5)

def expected_run_time(now: datetime, tz, run_time: str) -> datetime:
    """The most recent weekday run time at or before ``now``."""
    local_now = now.astimezone(tz) if tz else now.astimezone()
    try:
        hh, mm = (int(x) for x in run_time.split(":"))
    except ValueError:
        hh, mm = 7, 0
    day = local_now.date()
    for _ in range(8):
        moment = datetime.combine(day, time(hh, mm), tzinfo=local_now.tzinfo)
        if day.weekday() < 5 and moment <= local_now:
            return moment
        day -= timedelta(days=1)
    return local_now


def header(conn: sqlite3.Connection, now: datetime) -> dict:
    tz = zone(conn)
    snap = views.current_snapshot(conn)
    last = views.last_run(conn)
    linked = conn.execute("SELECT 1 FROM source s JOIN project p ON p.id = s.project_id WHERE p.state = 'ACTIVE' AND s.enabled = 1").fetchone()
    result = RUN_RESULT[last["result"]] if last else RUN_RESULT["NONE"]
    stale = None
    if linked:
        expected = expected_run_time(now, tz, hand.get_setting(conn, "run_time", "07:00") or "07:00")
        grace = expected + timedelta(minutes=30)
        local_now = now.astimezone(tz) if tz else now.astimezone()
        snap_time = local_stamp(snap["created_at"], tz) if snap else None
        if last and last["result"] == "FAILED" and (not snap or last["id"] > snap["run_id"]):
            stale = {"age": short_date(snap_time.isoformat()) if snap_time else "",
                     "reason": last["error"] or "", "failed": True}
        elif snap_time is not None and local_now >= grace and snap_time < expected:
            stale = {"age": short_date(snap_time.isoformat()), "failed": bool(last and last["result"] == "FAILED"),
                     "reason": "No run has published a snapshot since the scheduled run time."}
    return {"run": last, "result": result, "snapshot": snap, "snap_when": when_text(snap["created_at"], tz, now) if snap else "",
            "stale": stale, "running": views.running(conn), "linked": bool(linked)}


def freshness(feeds, tz, snapshot=None) -> dict:
    failed = sum(feed["settings"]["enabled"] == "1" and feed["last_run"] is not None
                 and feed["last_run"]["result"] == "FAILED" for feed in feeds.values())
    if failed:
        return {"cls": "crit", "icon": "✕", "word": f"{failed} {plural(failed, 'feed')} failed"}
    stamps = [run["ended_at"] or run["started_at"] for feed in feeds.values() if (run := feed["last_success"])]
    if stamps:
        latest = local_stamp(max(stamps, key=datetime.fromisoformat), tz)
        return {"cls": "good", "icon": "●", "word": f"Up to date · {latest:%H:%M}", "compact": f"{latest:%H:%M}"}
    if snapshot and not any(feed["last_run"] for feed in feeds.values()):
        read = local_stamp(snapshot["created_at"], tz)
        return {"cls": "unk", "icon": "●", "word": f"Read {short_date(read.isoformat())}"}
    return RUN_RESULT["NONE"]


def project_menu(conn, now):
    day = today(conn, now)
    options = []
    for project in hand.list_projects(conn, ("ACTIVE",)):
        gate, _ = split_next_gate(hand.list_gates(conn, project["id"]))
        note = "manual" if not any(source["enabled"] for source in hand.list_sources(conn, project["id"])) else "No next gate"
        if gate:
            view = gate_view(gate, day, hand.holiday_dates(conn, project["id"]), None)
            note = f"{view['key']} · {view['past']}d late" if view["is_past"] else f"{view['key']} in {view['left']}d"
        options.append({"row": project, "note": note})
    return options


# ---------------------------------------------------------------- evidence

def item_state(row: sqlite3.Row, run_state: sqlite3.Row | None = None) -> str:
    """The hand state wins (R-E1); otherwise the run's state; with no run, NOT_STARTED (R-E2)."""
    if row["hand_state"]:
        return row["hand_state"]
    return run_state["run_state"] if run_state else "NOT_STARTED"


@dataclass
class EvidenceSummary:
    counts: dict[str, int] = field(default_factory=dict)
    total: int = 0

    @property
    def segments(self) -> list[dict]:
        return [{"state": s, "n": self.counts[s], **ITEM_STATE[s]} for s in ("MET", "CANDIDATE", "IN_PROGRESS", "NOT_STARTED") if self.counts.get(s)]

    @property
    def line(self) -> str:
        if not self.total:
            return ""
        parts = [f"{self.counts.get('MET', 0)} of {self.total} met"]
        if self.counts.get("CANDIDATE"):
            parts.append(f"{self.counts['CANDIDATE']} candidate")
        if self.counts.get("WAIVED"):
            parts.append(f"{self.counts['WAIVED']} waived")
        return " · ".join(parts)


def summarise(states: list[str]) -> EvidenceSummary:
    summary = EvidenceSummary()
    for state in states:
        summary.counts[state] = summary.counts.get(state, 0) + 1
        summary.total += 1
    return summary


def gate_view(gate: sqlite3.Row, today_: date, holidays: set[date], confirmation: sqlite3.Row | None, tz=None) -> dict:
    gdate = date.fromisoformat(gate["date"])
    health = confirmation["value"] if confirmation else "UNKNOWN"
    return {
        "row": gate, "id": gate["id"], "key": gate["key"], "name": gate["name"], "date": gate["date"],
        "short": short_date(gate["date"]), "long": long_date(gate["date"]), "is_past": gdate < today_,
        "left": working_days_left(today_, gdate, holidays), "past": working_days_past(today_, gdate, holidays),
        "health": health, "status": STATUS[health], "confirmation": confirmation,
        "confirmed_on": short_date(local_stamp(confirmation["created_at"], tz).date().isoformat()) if confirmation else "",
        "outcome": OUTCOME.get(gate["outcome"]),
    }


def gate_proposal(view, proposal):
    if not proposal or view["outcome"]:
        return view
    view["proposal"] = dict(proposal, status=STATUS[proposal["value"]], reasons=json.loads(proposal["reasons"]))
    view["needs_call"] = not view["confirmation"] or view["confirmation"]["value"] != proposal["value"]
    view["status"] = STATUS[proposal["value"]] if view["needs_call"] else view["status"]
    return view


def blocker_view(b: sqlite3.Row, repos: dict[int, str]) -> dict:
    age = f"{b['age_days']}d" if b["age_days"] else "!"
    return {"row": b, "age": age, "word": BLOCKER_WORD.get(b["kind"], b["kind"]), "detail": b["detail"], "who": b["person_raw"],
            "model": b["kind"] == "STATED",
            "src": src_link(b, repos)}


# ---------------------------------------------------------------- V-1 Today

def pull_queue(conn, head, project=None):
    snap = head["snapshot"]
    sources = views.pull_sources(conn, snap["id"] if snap else None)
    if project:
        source_ids = {source["id"] for source in hand.list_sources(conn, project["id"])}
        sources = [source for source in sources if source["id"] in source_ids]
    refreshed = {s["id"] for s in sources if s["refreshed"]}
    groups = {label: [] for label in ("Needs attention", "Ready to merge", "Waiting", "Draft", "Unverified")}
    reviews = views.pull_reviews(conn, snap["id"] if snap else None)
    for pr in views.open_pulls(conn, snap["id"] if snap else None):
        if project and pr["project_id"] != project["id"]:
            continue
        stale = head["stale"] or pr["carried_over"] or pr["source_id"] not in refreshed
        result = assess(pr, stale=stale)
        look = PULL_STATUS[result.label]
        if result.label == "Needs attention":
            if pr["merge_status"] == "dirty":
                look = {"cls": "crit", "icon": "⚡", "word": "Conflict"}
            elif pr["checks_state"] == "FAILING" and not pr["ci_unread"]:
                look = {"cls": "crit", "icon": "✕", "word": "Checks failing"}
        groups[result.label].append({"pr": pr, "reason": result.reason, "look": look, "url": src_link(pr, {})["url"],
                                     "reviews": reviews.get((pr["project_id"], pr["source_id"], pr["number"]), [])})
    return {"groups": groups, "unread": [s for s in sources if not s["refreshed"]], "sources": sources}


PROBLEM_TOKEN = re.compile(
    r"https?://[^\s<>]+|[\w.-]+/[\w.-]+#\d+|\b\d+(?:[.,:/-]\d+)*\b", re.IGNORECASE,
)


def group_problems(problems):
    """Group saved problems by stage, adapter and the shape of their message."""
    groups = {}
    for problem in problems:
        message = PROBLEM_TOKEN.sub(
            lambda match: "[URL]" if "://" in match[0] else "[item]" if "#" in match[0] else "[number]",
            problem["reason"],
        )
        key = (problem["stage"], problem["adapter"], " ".join(message.split()))
        stage, adapter, label = key
        entry = groups.setdefault(key, {"stage": stage, "adapter": adapter, "label": label, "items": []})
        entry["items"].append(problem)
    return sorted(groups.values(), key=lambda entry: -len(entry["items"]))


DIGEST_INLINE = re.compile(
    r"`(?P<code>[^`\n]+)`|\[(?P<label>[^\[\]\n]+)\]\((?P<url>[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)\)"
    r"|\*\*(?P<strong>[^*\n]+)\*\*|(?<!\*)\*(?P<em>[^*\n]+)\*(?!\*)"
    r"|(?<!\w)_(?P<italic>[^_\n]+)_(?!\w)|^[ \t]*(?P<bare_url>https?://[^\s]+)[ \t]*$",
    re.MULTILINE,
)
MERGED_LINE = re.compile(r"^Merged PR #\d+\s+·\s+")


def digest_inline(text):
    """Escape all input and emit only the digest's supported inline elements."""
    def inline(match):
        if match["code"]:
            return f"<code>{match['code']}</code>"
        target = match["url"] or match["bare_url"]
        if target:
            url = unescape(target)
            try:
                parsed = urlsplit(url)
                if (parsed.scheme in ("http", "https") and parsed.hostname
                        and "\\" not in url and not any(ch.isspace() or ord(ch) < 32 for ch in url)):
                    return f'<a href="{target}" rel="noreferrer noopener">{match["label"] or target}</a>'
            except ValueError:
                pass
            return match[0]
        if match["strong"]:
            return f"<strong>{match['strong']}</strong>"
        return f"<em>{match['em'] or match['italic']}</em>"

    return DIGEST_INLINE.sub(inline, escape(text))


def digest_sections(text, headings=()):
    """Read saved plain-text digests, retaining paragraphs and runs of merged PRs."""
    if not text.strip():
        return []
    titles = {"My work", "Waiting on you", "Agent", "Run summary", "More project updates", *headings}
    sections = []
    for paragraph in re.split(r"\n[ \t]*\n", text.strip()):
        title, *lines = paragraph.splitlines()
        if (not sections or title in titles or title.endswith(" · Pull requests")
                or re.fullmatch(r"\w+ \d{2} \w+ \d{4}", title)):
            sections.append({"title": digest_inline(title), "blocks": []})
        else:
            lines.insert(0, title)
        blocks = sections[-1]["blocks"]
        if title == "Run summary":
            blocks.extend(("note", digest_inline(line)) for line in lines[:2])
            if lines[2:]:
                blocks.append(("problems", [digest_inline(line) for line in lines[2:]]))
            continue
        for merged, rows in groupby(lines, lambda line: bool(MERGED_LINE.match(line))):
            rows = list(rows)
            if merged:
                blocks.append(("merged", [digest_inline(line) for line in rows]))
            else:
                blocks.append(("note", digest_inline("\n".join(rows))))
    return sections


def build_today(conn: sqlite3.Connection, now: datetime, head: dict, project: sqlite3.Row | None = None) -> dict:
    day = today(conn, now)
    tz = zone(conn)
    snap = head["snapshot"]
    snap_id = snap["id"] if snap else None
    states = views.item_states(conn, snap_id)
    proposals = views.health_proposals(conn, snap_id)
    confirmations = hand.latest_confirmations(conn, list(proposals))
    repos = repos_of(conn)
    changes = {}
    for row in views.changes(conn, snap_id):
        changes.setdefault(row["project_id"], []).append(row)
    blocks = []
    open_ids: list[int] = []
    for p in [project] if project else hand.list_projects(conn):
        holidays = hand.holiday_dates(conn, p["id"])
        gates = hand.list_gates(conn, p["id"])
        nxt, later = split_next_gate(gates)
        open_ids += [g["id"] for g in gates if not g["outcome"]]
        sources = [s for s in hand.list_sources(conn, p["id"]) if s["enabled"]]
        blockers = sorted(views.snapshot_rows(conn, "blocker", snap_id, p["id"]), key=lambda b: -b["age_days"])
        aidlc = bool(views.facts(conn, snap_id, p["id"], "unit.exists"))
        block = {
            "project": p, "tile": COLOUR_TILE[p["colour"]], "colour": p["colour"], "next": None,
            "later": [{"key": g["key"], "short": short_date(g["date"]), "id": g["id"]} for g in later[:2]],
            "more_gates": max(0, len(later) - 2),
            "evidence": None, "sources": len(sources), "aidlc": aidlc,
            "blockers": [blocker_view(b, repos) for b in blockers[:4]], "blocker_count": len(blockers),
            "open_proposals": views.open_proposal_count(conn, p["id"]) if sources else 0,
            "changes": {label: len(items) for label, items in highlights(changes[p["id"]]).items()} if p["id"] in changes else {},
            "num_changes": len(changes.get(p["id"], [])),
        }
        if nxt is not None:
            conf = hand.latest_confirmations(conn, [nxt["id"]]).get(nxt["id"])
            block["next"] = gate_proposal(gate_view(nxt, day, holidays, conf, tz), proposals.get(nxt["id"]))
            items = hand.list_items(conn, [nxt["id"]])[nxt["id"]]
            block["evidence"] = summarise([item_state(i, states.get(i["id"])) for i in items])
        blocks.append(block)
    blocks.sort(key=lambda b: (b["next"] is None, b["next"]["date"] if b["next"] else "", b["project"]["name"].lower()))
    need = need_call_count(open_ids, {i: p["value"] for i, p in proposals.items()}, {i: c["value"] for i, c in confirmations.items()})
    problems = conn.execute("SELECT count(*) FROM run_problem WHERE run_id = ?", (snap["run_id"],)).fetchone()[0] if snap else 0
    read = conn.execute("SELECT count(DISTINCT source_id) FROM run_source WHERE run_id = ? AND ok = 1", (snap["run_id"],)).fetchone()[0] if snap else 0
    return {"day": day, "day_text": full_date(day), "blocks": blocks, "need": need, "count": len(blocks), "snapshot": snap,
            "pulls": pull_queue(conn, head, project), "head": head,
            "snap_when": when_text(snap["created_at"], tz, now) if snap else "", "sources_read": read, "problems": problems,
            "prose_failed": bool(snap and any(r["stage"] == "ST-4" and r["error"] for r in views.model_reads(conn, snap["run_id"])))}


# ---------------------------------------------------------------- My work and Graph

WORK_STATE = {
    key: {"cls": cls, "icon": icon, "word": word}
    for key, cls, icon, word in (
        ("NEEDS_YOU", "need", "⚑", "Needs you"),
        ("READY_TO_MERGE", "good", "✓", "Ready to merge"),
        ("AGENT_WORKING", "work", "⟳", "Agent working"),
        ("CONFLICT", "crit", "⚡", "Conflict"),
        ("NEW_INPUT", "warn", "✎", "New input"),
        ("CHECKS_FAILING", "crit", "✕", "Checks failing"),
        ("WAITING_REVIEW", "unk", "⧗", "Waiting review"),
        ("DRAFT", "unk", "◌", "Draft"),
        ("IDLE", "unk", "○", "Open"),
        ("OPEN", "unk", "○", "Open"),
        ("MERGED", "done", "●", "Merged"),
        ("CLOSED", "done", "●", "Closed"),
        ("NEW", "unk", "○", "New"),
        ("IN_WORK", "work", "⟳", "In work"),
        ("PR_OPEN", "work", "⇄", "PR open"),
        ("NOT_FOR_AGENT", "unk", "◌", "Not for agent"),
    )
}
PR_ORDER = {key: index for index, key in enumerate(WORK_STATE)}
PR_NEXT = {
    "NEEDS_YOU": "Answer the open escalation",
    "READY_TO_MERGE": "Review and merge on GitHub",
    "AGENT_WORKING": "Wait for the agent",
    "CONFLICT": "Resolve the merge conflict",
    "NEW_INPUT": "Review the new input",
    "CHECKS_FAILING": "Investigate the failing checks",
    "WAITING_REVIEW": "Wait for a review",
    "DRAFT": "Mark ready for review when complete",
    "IDLE": "No action pending",
}
ISSUE_STEPS = ("New", "Plan", "In work", "PR open", "Closed")
ISSUE_STAGE = {"NEEDS_YOU": 1, "IN_WORK": 2, "PR_OPEN": 3, "CLOSED": 4}


def open_work(item):
    return item["github_state"] == "OPEN"


def https_url(value):
    if not value or not value.startswith("https://") or "\\" in value or any(ch.isspace() or ord(ch) < 32 for ch in value):
        return ""
    try:
        return value if urlsplit(value).hostname else ""
    except ValueError:
        return ""


def work_ref(repository, number):
    return f"{repository.rsplit('/', 1)[-1]}#{number}"


def work_word(value):
    return value.replace("_", " ").capitalize() if value and value != "NONE" else "None"


def work_lists(conn, project_key):
    pulls = work.my_prs(conn, project_key)
    issues = work.my_issues(conn, project_key)
    reviews = work.reviews_owed(conn, project_key)
    return {"pulls": pulls, "issues": issues, "reviews": reviews, "work_counts": {
        "pulls": sum(map(open_work, pulls["items"])), "issues": sum(map(open_work, issues["items"])),
        "reviews": len(reviews["items"]),
    }}


def work_rows(conn, now, items):
    if not items:
        return []
    tz = zone(conn)
    pushed = {row["work_item_id"]: row for row in conn.execute("""
        SELECT a.work_item_id, a.pushed_sha, coalesce(a.ended_at, a.started_at) AS at,
                    (SELECT max(at) FROM work_event e WHERE e.work_item_id = a.work_item_id
                     AND e.kind IN ('PUSH', 'COMMENT', 'REVIEW', 'REVIEW_COMMENT', 'ASSIGNED', 'CLOSED')) AS last_input
        FROM agent_action a WHERE a.work_item_id IN (SELECT value FROM json_each(?))
        AND a.result = 'PUSHED' AND a.id = (
            SELECT id FROM agent_action WHERE work_item_id = a.work_item_id AND result = 'PUSHED' ORDER BY id DESC LIMIT 1
        )
    """, (json.dumps([item["id"] for item in items]),))}
    rows = []
    for item in items:
        details = item["details"]
        reviewers = ", ".join(dict.fromkeys(r["reviewer_raw"] for r in details.get("reviewers", ()) if r["reviewer_raw"]))
        turn = {"OWNER": "You", "AGENT": "Agent", "NOBODY": "Nobody",
                "REVIEWER": item["turn_person"] or details.get("turn_reviewer") or "Reviewer"}[item["turn"]]
        closing = details.get("closing_pr")
        action = pushed.get(item["id"])
        agent_last = bool(action and (
            (action["pushed_sha"] and item["head_sha"] == action["pushed_sha"])
            or ((not action["pushed_sha"] or not item["head_sha"])
                and action["at"] >= (action["last_input"] or ""))
        ))
        rows.append(dict(item, ref=work_ref(item["repository"], item["number"]), url=https_url(item["url"]),
                         href=work.work_href(item) if item["kind"] != "REVIEW_OWED" else https_url(item["url"]),
                         look=WORK_STATE.get(item["state"], WORK_STATE["OPEN"]), turn_label=turn,
                         updated=when_text(details.get("updated_at") or item["changed_at"], tz, now),
                         waiting_since=when_text(item["first_seen_at"], tz, now),
                         agent_last=agent_last, next_step=PR_NEXT.get(item["state"], ""),
                         review=work_word(item["review_state"]), reviewers=reviewers,
                         checks=work_word(item["checks_state"]), merge=work_word(item["merge_state"]),
                         step=ISSUE_STAGE.get(item["state"], 0),
                         closing_ref=work_ref(closing["repository"], closing["number"]) if closing else ""))
    return rows


def work_sources(conn, project_key):
    return conn.execute("""
        SELECT s.github_repo AS repository, coalesce(a.mode, 'OFF') AS mode
        FROM source s JOIN project p ON p.id = s.project_id LEFT JOIN source_agent a ON a.source_id = s.id
        WHERE s.enabled AND s.github_repo <> '' AND p.state = 'ACTIVE' AND (? IS NULL OR p.key = ?)
        ORDER BY s.github_repo
    """, (project_key, project_key)).fetchall()


def work_list(conn, now, data, page, selected, repository, sources):
    pulls = page == "pulls"
    all_items = data["items"]
    items = [item for item in all_items if not repository or item["repository"].casefold() == repository.casefold()]
    filters = [
        ("open", "Open", open_work),
        ("needs", "Your turn" if pulls else "Needs you",
         lambda item: open_work(item) and (item["turn"] == "OWNER" if pulls else item["state"] == "NEEDS_YOU")),
    ]
    if pulls:
        running = {row[0] for row in conn.execute("SELECT work_item_id FROM agent_action WHERE result IS NULL")}
        filters.extend((("agent", "Agent working", lambda item: item["id"] in running or item["state"] == "AGENT_WORKING"),
                        ("waiting", "Waiting review", lambda item: item["state"] == "WAITING_REVIEW"),
                        ("merged", "Merged", lambda item: item["github_state"] == "MERGED")))
    else:
        filters.extend((("withpr", "Has a PR", lambda item: item["state"] == "PR_OPEN"),
                        ("notagent", "Not for the agent", lambda item: item["state"] == "NOT_FOR_AGENT"),
                        ("closed", "Closed", lambda item: item["github_state"] == "CLOSED")))
    groups = {key: list(filter(match, items)) for key, _, match in filters}
    selected = selected if selected in groups else "open"
    rows = groups[selected]
    if pulls:
        rows.sort(key=lambda item: PR_ORDER.get(item["state"], len(PR_ORDER)))
    cards = [(label, sum(item["id"] in running for item in items) if key == "agent" else len(groups[key]))
             for key, label, _ in filters if key in
             (("open", "needs", "agent") if pulls else ("open", "needs", "withpr", "closed"))]
    if pulls:
        cards.append(("Ready to merge", sum(item["state"] == "READY_TO_MERGE" for item in items)))
    return {"rows": work_rows(conn, now, rows), "reason": data["reason"], "cards": cards, "selected": selected,
            "filters": [(key, label, len(groups[key])) for key, label, _ in filters], "repo": repository,
            "repositories": sorted({source["repository"] for source in sources}, key=str.casefold)}


def work_gate_tags(conn, now, projects):
    day, tz = today(conn, now), zone(conn)
    snapshot = views.current_snapshot(conn)
    proposals = views.health_proposals(conn, snapshot["id"] if snapshot else None)
    gates = [(project, split_next_gate(hand.list_gates(conn, project["id"]))[0]) for project in projects]
    confirmations = hand.latest_confirmations(conn, [gate["id"] for _, gate in gates if gate])
    tags = []
    for project, gate in gates:
        view = None
        if gate:
            view = gate_view(gate, day, hand.holiday_dates(conn, project["id"]), confirmations.get(gate["id"]), tz)
            gate_proposal(view, proposals.get(gate["id"]))
        tags.append({"project": project, "gate": view})
    return tags


def work_read_times(conn, project_key):
    stamps = dict(conn.execute("""
        SELECT c.part, max(c.read_at) FROM current_snapshot cs
        JOIN source_checkpoint c ON c.snapshot_id = cs.snapshot_id
        JOIN source s ON s.id = c.source_id JOIN project p ON p.id = s.project_id
        WHERE c.part IN ('PULLS', 'ISSUES') AND c.read_at <> '' AND s.enabled AND s.github_repo <> ''
          AND p.state = 'ACTIVE' AND (? IS NULL OR p.key = ?)
        GROUP BY c.part
    """, (project_key, project_key)))
    if len(stamps) < 2:
        # Older baselines recorded GitHub reads on the run, before feed checkpoints.
        legacy = conn.execute("""
            SELECT max(r.started_at) FROM run r JOIN run_source rs ON rs.run_id = r.id
            JOIN source s ON s.id = rs.source_id JOIN project p ON p.id = s.project_id
            WHERE r.feed = 'BASELINE' AND r.result IN ('OK', 'PARTIAL') AND rs.github_read
              AND s.enabled AND s.github_repo <> '' AND p.state = 'ACTIVE' AND (? IS NULL OR p.key = ?)
        """, (project_key, project_key)).fetchone()[0]
        for part in ("PULLS", "ISSUES"):
            stamps.setdefault(part, legacy)
    return stamps


def work_escalation_question(row, item):
    if row.get("rule") == "R-W6 case 4" and item["input_from"] == "ANYONE":
        return "This repository now accepts input from anyone who can comment."
    return row["question"]


def work_overview(conn, now, scope):
    project_key = scope["key"] if scope else None
    lists = work_lists(conn, project_key)
    need = work.needs_you(conn, project_key)
    rows = []
    gate_rows = {}
    for entry in need["items"]:
        if entry["kind"] == "GATE":
            gate = entry["gate"]
            group = gate_rows.get(gate["project_id"])
            if group is None:
                group = dict(entry, count=0)
                gate_rows[gate["project_id"]] = group
                rows.append(group)
            group["count"] += 1
            continue
        item = entry.get("item")
        if item:
            url = https_url(item["url"])
            if entry["kind"] == "ESCALATION" and item["kind"] != "REVIEW_OWED":
                escalation = entry["escalation"]
                url = f"{work.work_href(item)}#escalation-{escalation['id']}"
                entry = dict(entry, escalation=dict(escalation, question=work_escalation_question(escalation, item)))
            entry = dict(entry, ref=work_ref(item["repository"], item["number"]), url=url)
        rows.append(entry)
    prs = sorted(filter(open_work, lists["pulls"]["items"]), key=lambda item: PR_ORDER.get(item["state"], len(PR_ORDER)))
    tz = zone(conn)
    reads = {part.lower(): f"read {when_text(stamp, tz, now)}" if stamp else "not yet read"
             for part, stamp in work_read_times(conn, project_key).items()}
    modes = {}
    for source in work_sources(conn, project_key):
        modes.setdefault(source["mode"], []).append(source["repository"])
    projects = [scope] if scope else hand.list_projects(conn, ("ACTIVE",))
    return {"day_text": full_date(today(conn, now)), "needs_count": need["count"], "needs_rows": rows,
            "agent_paused": hand.get_setting(conn, "agent_paused", "0").lower() in ("1", "true", "on", "yes"),
            "reason": need["reason"], "reads": reads,
            "modes": [f"{mode} on {', '.join(repos)}" for mode, repos in modes.items()],
            "pull_rows": work_rows(conn, now, prs),
            "issue_rows": work_rows(conn, now, list(filter(open_work, lists["issues"]["items"]))),
            "owed_rows": work_rows(conn, now, lists["reviews"]["items"]),
            "gates": work_gate_tags(conn, now, projects), "work_counts": lists["work_counts"]}


def agent_settings(conn, config, project_key):
    from ..model import codex_editor

    sources = conn.execute("""
        SELECT s.id, s.github_repo, p.name AS project, coalesce(a.mode, 'OFF') AS mode,
               coalesce(a.input_from, 'TEAM') AS input_from,
               coalesce(a.check_command, '') AS check_command, coalesce(a.protected_paths, '[]') AS protected_paths,
               coalesce(a.branch_prefix, 'pmd/') AS branch_prefix, coalesce(a.max_lines, 200) AS max_lines,
               coalesce(a.max_files, 10) AS max_files, coalesce(a.check_network, 0) AS check_network,
               coalesce(a.merge_approved, 0) AS merge_approved, coalesce(a.merge_method, 'SQUASH') AS merge_method,
               coalesce(a.merge_exclude_bases, '[]') AS merge_exclude_bases, coalesce(a.merge_wait_minutes, 10) AS merge_wait_minutes,
               coalesce(a.delete_branch, 0) AS delete_branch, coalesce(a.rerequest_review, 1) AS rerequest_review
        FROM source s JOIN project p ON p.id = s.project_id LEFT JOIN source_agent a ON a.source_id = s.id
        WHERE p.state <> 'ARCHIVED' AND s.github_repo <> '' AND (? IS NULL OR p.key = ?)
        ORDER BY p.name, s.github_repo
    """, (project_key, project_key))
    keys = ("agent_daily_budget_usd", "agent_action_budget_usd", "agent_actions_per_tick", "agent_attempts_per_day")
    limits = {key: hand.get_setting(conn, key, "2") for key in keys}
    limits.update({key: hand.get_setting(conn, key, "10") for key in ("agent_poll_seconds", "agent_refresh_minutes")})
    model = work.agent_model(conn)
    cli_status, isolation_error = codex_editor.status(config, model["provider"])
    suggestions = dict(codex=work.AGENT_MODEL_DEFAULTS["model"], claude=config.claude_model or "")
    return {"agent_sources": [dict(row, protected_paths="\n".join(json.loads(row["protected_paths"])),
                                  merge_exclude_bases="\n".join(json.loads(row["merge_exclude_bases"]))) for row in sources],
            "agent_limits": limits,
            "agent_model": model, "model_suggestions": suggestions, "agent_cli_status": cli_status,
            "agent_isolation_error": isolation_error,
            "model_options": sorted({model["model"], *suggestions.values(), config.codex_model or ""} - {""}),
            "write_token_status": work.write_token_status(config.data_dir)}


def work_reviews(conn, now, project_key):
    lists = work_lists(conn, project_key)
    waiting = work.waiting_on_others(conn, project_key)["items"]
    return {"owed_rows": work_rows(conn, now, lists["reviews"]["items"]),
            "waiting_rows": work_rows(conn, now, [item for item in waiting if item["kind"] == "PR"]),
            "reason": lists["reviews"]["reason"], "work_counts": lists["work_counts"]}


def work_source_link(conn, link, repositories):
    source = src_link(link, repositories)
    source["url"] = https_url(source["url"])
    if not source["url"] and link["read_by"] == "MODEL" and link.get("src_path"):
        fact = conn.execute("""
            SELECT id, snapshot_id FROM fact
            WHERE snapshot_id = coalesce(?, (SELECT snapshot_id FROM current_snapshot))
              AND kind = 'link.stated' AND read_by = 'MODEL' AND quote = ?
              AND src_source_id IS ? AND src_commit IS ? AND src_path = ? AND src_line_from IS ?
            ORDER BY id LIMIT 1
        """, (link.get("snapshot_id"), link["quote"], link["src_source_id"], link["src_commit"],
              link["src_path"], link["src_line_from"])).fetchone()
        if fact:
            source["url"] = f"/facts/{fact['id']}?snapshot={fact['snapshot_id']}"
    return dict(source, read_by=work_word(link["read_by"]))


ESCALATION_KIND_LABELS = {
    "UNSURE": "The agent wasn't sure",
    "RULE": "Needs your OK",
    "QUESTION": "A reviewer asked",
    "APPROVE_PUSH": "Approve the push",
    "APPROVE_MERGE": "Approve the merge",
    "CHECKS": "Checks still fail",
    "LIMIT": "Today's limit reached",
    "PLAN": "Approve the plan",
    "CLOSE": "Close the issue?",
}
ESCALATION_REASONS = {
    "R-W6 case 1": "It stopped instead of guessing.",
    "R-W6 case 2": "The change touches protected files.",
    "R-W6 case 3": "The change goes past this item's scope or size limit.",
    "R-W6 case 6": "A reviewer's input needs your call.",
    "R-W6 case 8": "The issue plan needs your call.",
    "R-W6 case 9": "Today's agent budget is used up.",
    "R-W8": "The agent stops after {tries} a day on the same task. If you answer, it tries again at its next run.",
    "R-W3": "The prepared change can no longer be applied as it was.",
    "R-W11": "The prepared change can no longer be applied as it was.",
    "Credential scan": "The change looks like it contains a credential.",
}


def work_escalation_inputs(context, events):
    inputs = []
    for event_id in context.get("event_ids", ()):
        if event := events.get(str(event_id)):
            excerpt = " ".join(event["body"].split())
            if len(excerpt) > 160:
                excerpt = excerpt[:159].rstrip() + "…"
            inputs.append(dict(author=event["actor_raw"] or "Unknown", label=work_word(event["kind"]),
                               excerpt=excerpt, url=https_url(event["url"])))
    if inputs:
        return inputs

    labels = {"pullrequestreview-": "Review", "issuecomment-": "Comment", "discussion_r": "Line comment"}
    for value in context.get("input_urls", ()):
        if isinstance(value, str) and (url := https_url(value)):
            fragment = urlsplit(url).fragment
            label = next((label for prefix, label in labels.items() if fragment.startswith(prefix)), "Link")
            inputs.append(dict(author="", label=label, excerpt="", url=url))
    return inputs


def outside_team_reason(inputs, item, trusted):
    names = list(dict.fromkeys(author for entry in inputs if (author := entry["author"]) and author != "Unknown"))
    if not names and item["kind"] == "ISSUE" and (author := item.get("author_raw")):
        names = [author]
    names = [name for name in names if name.lower().removeprefix("@") not in trusted]
    if not names:
        return "The input came from someone outside the project team."
    if len(names) == 1:
        return f"{names[0]} is not on the project team."
    if len(names) > 4:
        people = f"{', '.join(names[:3])} and {len(names) - 3} others"
    else:
        people = f"{', '.join(names[:-1])} and {names[-1]}"
    return f"{people} are not on the project team."


def work_escalation(conn, row, events, item, trusted, artifact):
    context = json.loads(row["context"])
    options = work.escalation_options(row)
    kind, rule, prepared = row["kind"], row["rule"], row["prepared"]
    choices = []
    instruction = None
    for index, option in enumerate(options):
        if not option or option == "TEXT":
            continue
        recommended = index == row["recommended"]
        label = option.strip()
        if label.endswith("…"):
            if instruction is None:
                label = label.removesuffix("…").partition(":")[0].strip()
                instruction = dict(value=option, label=label, recommended=recommended,
                                   placeholder="Dollar amount, for example 5" if kind == "LIMIT" else "Tell the agent what to do…")
        else:
            choices.append(dict(value=option, label=option, recommended=recommended))

    inputs = work_escalation_inputs(context, events)
    kind_label = ESCALATION_KIND_LABELS.get(kind, kind.replace("_", " ").capitalize())
    reason = ESCALATION_REASONS.get(rule, "")
    team_href = ""
    if rule == "R-W6 case 4" and item["input_from"] == "TEAM":
        reason = outside_team_reason(inputs, item, trusted)
        project_key = item.get("project_key")
        project_query = f"p={url_quote(project_key, safe='')}&" if project_key else ""
        team_href = f"/settings/project?{project_query}tab=sources#project-team"
    elif rule == "R-W8":
        if kind == "UNSURE":
            kind_label = "Attempt limit"
        tries = "one try" if queue.attempt_limit(conn) == 1 else "two tries"
        reason = reason.format(tries=tries)

    has_diff = bool(row["action_id"] and prepared.endswith("/diff.patch") and artifact(row["action_id"], "diff.patch"))
    has_log = bool(row["action_id"] and prepared.endswith("/check.log") and artifact(row["action_id"], "check.log"))
    urls = [context.get("url"), *context.get("input_urls", ())]
    return dict(row, options=options, context=context, has_diff=has_diff, has_log=has_log,
                source_urls=list(dict.fromkeys(url for value in urls if isinstance(value, str) and (url := https_url(value)))),
                editable=kind in ("PLAN", "CLOSE", "QUESTION"),
                prepared="" if prepared.endswith(("/diff.patch", "/check.log")) else prepared,
                kind_label=kind_label, question=work_escalation_question(row, item),
                reason=reason, team_href=team_href, choices=choices, instruction=instruction,
                also_asked=[work_escalation_question(case, item) for case in context.get("cases", ())
                            if (case.get("question") or "").strip()],
                inputs=inputs, head_short=context.get("head_sha", "")[:7])


def work_chat(conn, item):
    can_send = item["github_state"] == "OPEN"
    step = work.chat_step(conn, item["id"]) if can_send else ""
    return {
        "can_send": can_send,
        "step": step,
        "pending": can_send and bool(step or work.pending_chat(conn, item["id"]) or work.chat_approval_pending(conn, item["id"])),
        "messages": [
            dict(row, html=digest_inline(row["body"]),
                 commit_url=(f"https://github.com/{item['repository']}/commit/{url_quote(row['pushed_sha'], safe='')}"
                             if row["role"] == "AGENT" and row["pushed_sha"] else ""))
            for row in work.chat_messages(conn, item["id"])
        ],
    }


def work_escalations(conn, item, rows, events, artifact):
    trusted = (work.trusted_logins(conn, item["project_id"], item["source_id"])
               if any(row["rule"] == "R-W6 case 4" for row in rows) else set())
    return [work_escalation(conn, row, events, item, trusted, artifact) for row in rows]


def work_detail(conn, now, detail, artifact):
    item = work_rows(conn, now, [detail["item"]])[0]
    sources = {row["id"]: row["github_repo"] for row in conn.execute("SELECT id, github_repo FROM source")}
    owner = {(row["source_id"], row["kind"], row["number"]): row
             for rows in (work.my_prs(conn), work.my_issues(conn)) for row in rows["items"]}
    links = []
    key = item["source_id"], item["kind"], item["number"]
    closing = item["details"].get("closing_pr")
    closing_url = ""
    if closing:
        candidates = [pr for pr in owner.values() if pr["kind"] == "PR"
                      and all(pr[field] == closing.get(field) for field in ("source_key", "repository", "number"))]
        scoped = next((pr for pr in candidates if pr["project_key"] == item["project_key"]), None)
        pr = scoped or (candidates[0] if len(candidates) == 1 else None)
        closing_url = (work.work_href(pr) if pr else https_url(closing.get("url"))
                       or https_url(item_url(closing["repository"], "PR", closing["number"])))
    for link in detail["links"]:
        start, target = endpoints(link)
        other = target if start == key else start
        sid, kind, number = other
        if kind == "OUTSIDE":
            label, url = link["to_url"], https_url(link["to_url"])
        else:
            label = work_ref(sources[sid], number)
            url = work.work_href(owner[other]) if other in owner else https_url(item_url(sources[sid], kind, number))
        if closing and target == key and link["kind"] == "CLOSES" and start in owner:
            pr = owner[start]
            if (pr["repository"], pr["number"]) == (closing["repository"], closing["number"]):
                closing_url = url
        links.append({"kind": link["kind"], "label": label, "url": url, "source": work_source_link(conn, link, sources)})
    tz = zone(conn)
    activity = []
    control = controls(detail["controls"])
    for event in detail["events"]:
        activity.append(dict(event, label=work_word(event["kind"]), when=when_text(event["at"], tz, now),
                             url=https_url(event["url"]), badge="hand",
                             dismissible=work.dismissible_input(item, event, control)))
    doubt_links = defaultdict(list)
    if item["kind"] == "PR":
        for reply in work.pr_doubt_replies(conn, item["id"]):
            if url := https_url(reply["sent_url"]):
                doubt_links[reply["action_id"]].append(url)
    for action in detail["agent_actions"]:
        at = action["ended_at"] or action["started_at"]
        sha = action["pushed_sha"]
        activity.append(dict(action, at=at, when=when_text(at, tz, now), label=work_word(action["kind"]),
                             body=action["summary"], badge="agent", result_label=work_word(action["result"] or "RUNNING"),
                             has_diff=bool(artifact(action["id"], "diff.patch")),
                             has_log=bool(artifact(action["id"], "check.log")),
                             commit_url=f"https://github.com/{item['repository']}/commit/{url_quote(sha, safe='')}" if sha else "",
                             replies=[url for value in json.loads(action["reply_urls"])
                                      if (url := https_url(value)) and url not in doubt_links[action["id"]]],
                             doubt_links=doubt_links[action["id"]]))
    activity.sort(key=lambda entry: (datetime.fromisoformat(entry["at"]), entry["id"]), reverse=True)
    events = {str(event["id"]): event for event in detail["events"]}
    escalations = work_escalations(conn, item, detail["open_escalations"], events, artifact)
    owners, _ = work.owner_logins(conn, item["project_id"])
    chat = work_chat(conn, item) if work.chat_available(dict(item, mode=item["agent_mode"]), owners) else None
    return {"item": item, "links": links, "activity": activity, "escalations": escalations, "closing_url": closing_url,
            "item_control": control, "chat": chat,
            "agent_next_step": queue.pr_next_step(conn, item["id"], now.astimezone(tz)) if item["kind"] == "PR" else ""}


def work_graph(conn, project_key, scope, open_filter, gates_filter, view):
    mine = scope != "all"
    open_only = open_filter not in ("0", "false", "off")
    gates = gates_filter in ("1", "true", "on")
    table = view == "table"
    data = work.graph_data(conn, project_key, "mine" if mine else "all", open_only, gates)
    nodes = {}
    for node in data["nodes"]:
        kind = node["kind"]
        url = node.get("href") or https_url(node.get("url"))
        if not url and not node.get("url") and kind in ("PR", "ISSUE"):
            url = https_url(item_url(node["repository"], kind, node["number"]))
        if kind == "GATE":
            key = url_quote(node["project_key"], safe="")
            url = f"/p/{key}?tab=gates&p={key}#g-{node['number']}"
        label = (work_ref(node["repository"], node["number"]) if kind in ("PR", "ISSUE")
                 else node.get("title") or node.get("url"))
        nodes[node["id"]] = dict(node, href=url, url=https_url(node.get("url")), label=label)
    repos = repos_of(conn)
    links = []
    for link in data["links"]:
        start, target = nodes[link["source"]], nodes[link["target"]]
        citation = work_source_link(conn, link, repos)
        if link["kind"] == "EVIDENCE_FOR":
            citation = dict(citation, url=target["href"], label="Gate evidence")
        links.append(dict(link, src_url=citation["url"], citation=citation, start=start, end=target))
    limit = len(nodes) > 150
    return {"mine": mine, "open_only": open_only, "show_gates": gates, "table": table, "limit": limit,
            "reason": data["reason"], "links": links, "node_count": len(nodes),
            "svg": render_svg(nodes.values(), links) if nodes and not table and not limit else ""}


# ---------------------------------------------------------------- V-5 Project

def build_project(conn: sqlite3.Connection, project: sqlite3.Row, now: datetime) -> dict:
    day = today(conn, now)
    tz = zone(conn)
    holidays = hand.holiday_dates(conn, project["id"])
    gates = hand.list_gates(conn, project["id"])
    closed = [g for g in hand.list_gates(conn, project["id"], include_closed=True) if g["closed_at"]]
    confs = hand.latest_confirmations(conn, [g["id"] for g in gates])
    items = hand.list_items(conn, [g["id"] for g in gates])
    links = hand.list_links(conn, [i["id"] for its in items.values() for i in its])
    snap = views.current_snapshot(conn)
    states = views.item_states(conn, snap["id"] if snap else None)
    proposals = views.health_proposals(conn, snap["id"] if snap else None)
    gate_views = []
    for g in gates:
        view = gate_proposal(gate_view(g, day, holidays, confs.get(g["id"]), tz), proposals.get(g["id"]))
        view["items"] = []
        for i in items[g["id"]]:
            state = item_state(i, states.get(i["id"]))
            run = states.get(i["id"])
            view["items"].append({"row": i, "state": state, "look": ITEM_STATE[state], "links": links[i["id"]],
                                  "reason": run["reason"] if run and not i["hand_state"] else ""})
        view["summary"] = summarise([it["state"] for it in view["items"]])
        view["history"] = [{"row": c, "when": f"{local_stamp(c['created_at'], tz):%a %d %b %Y, %H:%M}"}
                           for c in hand.confirmation_history(conn, g["id"])]
        gate_views.append(view)
    tasks = [{"row": t, "late": task_days_late(t, day, holidays)} for t in hand.list_tasks(conn, project["id"])]
    sources = hand.list_sources(conn, project["id"])
    reads = views.last_source_reads(conn, project["id"])
    team = hand.project_team_details(conn, project["id"])
    team_ids = {member["id"] for member in team}
    return {
        "project": project, "tile": COLOUR_TILE[project["colour"]], "day": day, "gates": gate_views, "closed": closed,
        "tasks": tasks, "late_count": sum(1 for t in tasks if t["late"]), "holidays": hand.list_holidays(conn, project["id"]),
        "global_holidays": hand.list_holidays(conn), "people": hand.list_people(conn), "link_kinds": LINK_WORD,
        "sources": [{"row": s, "read": reads.get(s["id"]), "read_when": when_text(reads[s["id"]]["commit_date"], tz, now) if s["id"] in reads and reads[s["id"]]["commit_date"] else ""} for s in sources],
        "setting": hand.project_setting(conn, project["id"]),
        "team": team, "other_people": [person for person in hand.people_with_projects(conn) if person["id"] not in team_ids],
        "onboardings": views.onboardings(conn, project["id"])[:5],
        "default_owner": hand.person_with_github(conn, work.owner_person_id(conn)),
        "work_owner": hand.person_with_github(conn, work.owner_person_id(conn, project["id"])),
        "open_proposals": views.open_proposal_count(conn, project["id"]),
    }


# ---------------------------------------------------------------- V-3 Units

def build_units(conn: sqlite3.Connection, project: sqlite3.Row) -> dict:
    snap = views.current_snapshot(conn)
    sid = snap["id"] if snap else None
    pid = project["id"]
    unit_names = [f["subject_key"] for f in views.facts(conn, sid, pid, "unit.exists")]
    states = views.snapshot_rows(conn, "unit_state", sid, pid)
    stages = views.snapshot_rows(conn, "unit_stage_state", sid, pid)
    names = sorted(set(unit_names) | {s["unit"] for s in states})
    plans = views.facts(conn, sid, pid, "plan.steps")
    prs = [p for p in views.snapshot_rows(conn, "pr_state", sid, pid) if p["state"] == "OPEN"]
    blockers = views.snapshot_rows(conn, "blocker", sid, pid)
    disagreements = {(f["subject_key"], f["value"].get("folders")): f for f in views.facts(conn, sid, pid, "source.disagreement")}
    stale = views.facts(conn, sid, pid, "source.stale_input")
    repos = repos_of(conn)
    rows = []
    counts = {"design": 0, "code": 0, "none": 0}
    for name in names:
        cells = []
        for stage in STAGES:
            here = [s for s in stages if s["unit"] == name and s["stage"] == stage.key]
            state = "APPROVED" if any(s["state"] == "APPROVED" for s in here) else ("ARTIFACT_PRESENT" if here else "NONE")
            flag = disagreements.get((name, stage.key))
            cells.append({"state": state, "flag": flag, "src": src_link(here[0], repos) if here else {"url": "", "label": ""}})
        unit_state = next((s for s in states if s["unit"] == name), None)
        plan = next((p for p in plans if p["subject_key"].startswith(name + "-")), None)
        unit_blockers = [b for b in blockers if (b["subject_type"] == "UNIT" and b["subject_key"] == name)
                         or (b["subject_type"] == "PR" and any(str(p["number"]) == b["subject_key"] and p["unit"] == name for p in prs))]
        started = [c for c in cells if c["state"] != "NONE"]
        if cells[-1]["state"] != "NONE":
            counts["code"] += 1
        elif started:
            counts["design"] += 1
        else:
            counts["none"] += 1
        rows.append({"unit": name, "lead": unit_state["lead_raw"] if unit_state else "", "status": unit_state["status"] if unit_state else "",
                     "cells": cells, "plan": plan["value"] if plan else None, "prs": sum(1 for p in prs if p["unit"] == name),
                     "blockers": len(unit_blockers)})
    return {"project": project, "stages": STAGES, "rows": rows, "counts": counts, "stale": stale[0] if stale else None,
            "stale_src": src_link(stale[0], repos) if stale else None, "snapshot": snap}


# ---------------------------------------------------------------- V-2 Timeline

TIMELINE_COLOURS = {"IN_PROGRESS": "bar-progress", "DONE": "bar-done", "NOT_STARTED": "bar-idle",
                    "BLOCKED": "bar-late", "DEFERRED": "bar-deferred"}


def project_tasks(conn: sqlite3.Connection, project: sqlite3.Row, day: date, *, include_hand: bool = False) -> list[dict]:
    snap = views.current_snapshot(conn)
    holidays = hand.holiday_dates(conn, project["id"])
    out = []
    settings = hand.project_setting(conn, project["id"])
    enabled = {s["id"] for s in hand.list_sources(conn, project["id"]) if s["enabled"]}
    for t in views.snapshot_rows(conn, "task_state", snap["id"] if snap else None, project["id"]):
        if (not is_wbs_path(t["src_path"] or "") or t["src_source_id"] not in enabled or
                t["src_source_id"] != settings["wbs_source_id"] or t["src_path"] != settings["wbs_path"]):
            continue
        out.append({"key": t["key"], "title": t["title"], "owner": t["owner_raw"], "gate": (t["wbs_gates"] or t["gate_key"] or "").split(";")[0],
                    "start": t["start"], "finish": t["finish"], "status": t["status"], "origin": "WBS",
                    "late": task_days_late(t, day, holidays), "row": t})
    if not include_hand:
        return out
    for t in hand.list_tasks(conn, project["id"]):
        out.append({"key": t["key"], "title": t["title"], "owner": t["owner"] or "", "gate": t["gate_key"], "start": t["start"],
                    "finish": t["finish"], "status": t["status"], "origin": "HAND", "late": task_days_late(t, day, holidays), "row": t})
    return out


def timeline_svg(tasks: list[dict], day: date) -> str:
    """V-2 drawn on the server as SVG (Design §6-2). Late and blocked are labelled in text."""
    dated = [t for t in tasks if t["start"] or t["finish"]]
    if not dated:
        return ""
    dates = [date.fromisoformat(d) for t in dated for d in (t["start"], t["finish"]) if d] + [day]
    first = min(dates) - timedelta(days=min(dates).weekday())
    last = max(dates) + timedelta(days=3)
    span = max((last - first).days, 14)
    left, top, rh = 8, 42, 32
    right = max(700, min(span * 12, 2200))
    width = right + 140
    dw = (right - left) / span

    def x(d: date) -> float:
        return left + (d - first).days * dw

    groups: dict[str, list[dict]] = {}
    for t in sorted(dated, key=lambda t: (t["start"] or t["finish"], t["key"])):
        groups.setdefault(t["gate"] or "", []).append(t)
    order = list(groups)
    height = top + sum(len(groups[k]) + 1 for k in order) * rh + 10
    labels = [f'<div class="timeline-labels"><strong class="timeline-date">Today · {day:%a} {day.day} {day:%b}</strong>']
    out = [f'<svg class="timeline" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Timeline of tasks and gates. The table view has the same rows.">']
    d = first
    while d <= last:
        if d.weekday() == 5 and dw >= 3:
            out.append(f'<rect class="weekend" x="{x(d):.1f}" y="{top}" width="{2 * dw:.1f}" height="{height - top - 6}"/>')
        if d.weekday() == 0 and ((d - first).days // 7) % max(1, int(50 / (7 * dw)) + 1) == 0:
            out.append(f'<line class="week" x1="{x(d):.1f}" x2="{x(d):.1f}" y1="{top - 6}" y2="{height - 6}"/>')
            out.append(f'<text x="{x(d) + 4:.1f}" y="{top - 12}">{d.day} {d:%b}</text>')
        d += timedelta(days=1)
    tx = x(day) + dw / 2
    out.append(f'<line class="today-line" x1="{tx:.1f}" x2="{tx:.1f}" y1="{top - 6}" y2="{height - 6}"/>')
    y = top
    for key in order:
        title = key or "No gate"
        labels.append(f'<strong title="{escape(title)}">{escape(title)}</strong>')
        y += rh
        for t in groups[key]:
            start = date.fromisoformat(t["start"] or t["finish"])
            finish = date.fromisoformat(t["finish"] or t["start"])
            bx, bw = x(start), max((finish - start).days + 1, 1) * dw
            name = escape(f"{t['key']} · {t['title']}")
            labels.append(f'<span title="{name}">{name}</span>')
            colour = "bar-late" if t["late"] else TIMELINE_COLOURS.get(t["status"], "bar-idle")
            out.append(f'<rect class="{colour}" x="{bx:.1f}" y="{y + 8}" width="{max(bw, 6):.1f}" height="14" rx="7"><title>{escape(t["key"])} {escape(t["title"])}: {escape(TASK_STATUS_WORD.get(t["status"], "Unknown"))}</title></rect>')
            end = bx + max(bw, 6)
            label = ""
            if t["late"]:
                lw = max(x(day + timedelta(days=1)) - end - 2, 6)
                out.append(f'<rect class="bar-late" x="{end + 2:.1f}" y="{y + 8}" width="{lw:.1f}" height="14" rx="7"/>')
                end += 2 + lw
                label = f"{t['late']}d late"
            if t["status"] == "BLOCKED":
                label = "blocked" + (f" · {label}" if label else "")
            elif t["status"] == "DONE":
                label = "✓ done"
            elif t["status"] == "DEFERRED":
                label = "deferred"
            if label:
                style = ' class="warnlabel"' if (t["late"] or t["status"] == "BLOCKED") else ""
                out.append(f'<text x="{end + 7:.1f}" y="{y + 19}"{style}>{escape(label)}</text>')
            y += rh
    out.append("</svg>")
    return "".join([*labels, "</div>", *out])


# ---------------------------------------------------------------- V-9 Onboarding review

def proposal_origin(p: dict, repos: dict[int, str]) -> dict:
    src = src_link(_RowLike(p), repos)
    if p["kind"] == "GATE":
        where = src["label"]
        words = {"PLAN_TABLE": f"from a table in {where}", "WBS": f"from the WBS, {where}", "PROSE": f"from prose in {where}"}
        src["words"] = words.get(p["date_origin"], f"from {where}")
    else:
        src["words"] = ("read by program, " if p["read_by"] == "PROGRAM" else "read from prose, ") + src["label"]
    return src


class _RowLike(dict):
    def keys(self):  # noqa: D401 - mimic sqlite3.Row for src_link
        return super().keys()


def build_review(conn: sqlite3.Connection, project: sqlite3.Row, onboarding: sqlite3.Row, now: datetime) -> dict:
    tz = zone(conn)
    repos = repos_of(conn)
    proposals = views.proposals_with_decisions(conn, onboarding["id"])
    gate_keys = {g["key"] for g in hand.list_gates(conn, project["id"])}
    groups: dict[str, list[dict]] = {k: [] for k in KIND_WORD}
    for p in proposals:
        p["origin"] = proposal_origin(p, repos)
        p["gate_ready"] = p["kind"] != "EVIDENCE" or p["payload"].get("gate_key") in gate_keys
        groups[p["kind"]].append(p)
    return {
        "project": project, "onboarding": onboarding, "groups": groups, "kind_word": KIND_WORD,
        "open": sum(1 for p in proposals if p["open"]), "total": len(proposals),
        "sources": views.onboarding_sources(conn, onboarding["id"]), "problems": views.onboarding_problems(conn, onboarding["id"]),
        "took": run_duration(onboarding), "started": when_text(onboarding["started_at"], tz, now),
        "tile": COLOUR_TILE[project["colour"]],
    }


def json_pretty(value) -> str:
    return json.dumps(value, indent=1, ensure_ascii=False)
