"""Checks for shared presentation helpers and template classes."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import re

import pytest

from pmd.data import hand, run as records
from pmd.web import present

from .conftest import NOW, post


WEB = Path(__file__).resolve().parents[1] / "pmd" / "web"
JINJA_EXPRESSION = re.compile(r"{{.*?}}", re.DOTALL)
JINJA_TAG = re.compile(r"{%.*?%}|{#.*?#}", re.DOTALL)
CLASS_ATTRIBUTE = re.compile(r"""(?<![\w:-])class\s*=\s*(["'])(.*?)\1""", re.DOTALL)
CLASS_SELECTOR = re.compile(r"\.([a-zA-Z_][\w-]*)")
JS_STRING = re.compile(r"""(["'`])((?:\\.|(?!\1).)*?)\1""", re.DOTALL)
# Use this only for classes consumed by hooks outside the stylesheet and local scripts.
HOOK_ONLY = set()


def test_template_classes_have_styles_or_js_hooks():
    css = re.sub(r"/\*.*?\*/", "", (WEB / "static" / "pmd.css").read_text(), flags=re.DOTALL)
    known = set(CLASS_SELECTOR.findall(css)) | HOOK_ONLY
    for script in (WEB / "static").glob("*.js"):
        js = re.sub(r"/\*.*?\*/", "", script.read_text(), flags=re.DOTALL)
        for _, literal in JS_STRING.findall(js):
            known.update(CLASS_SELECTOR.findall(literal))
            if re.fullmatch(r"[a-zA-Z_][\w-]*", literal):
                known.add(literal)

    missing = {}
    for template in sorted((WEB / "templates").rglob("*.html")):
        markup = JINJA_TAG.sub(" ", JINJA_EXPRESSION.sub("@jinja@", template.read_text()))
        classes = {name for _, value in CLASS_ATTRIBUTE.findall(markup)
                   for name in value.split() if "@jinja@" not in name}
        if classes - known:
            missing[template.name] = sorted(classes - known)
    assert not missing, f"Classes without CSS or JavaScript hooks: {missing}"


@pytest.mark.parametrize(("seconds", "expected"), [
    (None, ""),
    (0, "0 s"),
    (56, "56 s"),
    (60, "1 min 0 s"),
    (725, "12 min 5 s"),
    (3599, "59 min 59 s"),
    (3600, "1 h 0 min"),
    (12000, "3 h 20 min"),
    (86400, "1 d 0 h"),
    (599456, "6 d 22 h"),
])
def test_run_duration(seconds, expected):
    start = datetime(2026, 11, 24, 9, tzinfo=UTC)
    end = (start + timedelta(seconds=seconds)).isoformat() if seconds is not None else None
    assert present.run_duration({"started_at": start.isoformat(), "ended_at": end}) == expected


def test_freshness_and_stale_notice_with_a_baseline_snapshot(client, conn):
    project = hand.create_project(conn, "FIXTURE", "Fixture project")
    hand.add_source(conn, project, "https://github.com/example-fixtures/layout")
    snapshot_at = NOW - timedelta(days=1)
    run = records.start_run(conn, "HAND", "", True, snapshot_at)
    records.end_run(conn, run, "OK")
    records.publish(conn, records.new_snapshot(conn, run, snapshot_at))

    page = client.get("/today").text
    assert "Read Mon 23 Nov" in page
    assert 'id="stale-banner" class="stale"' in page
    assert "Showing an old snapshot from Mon 23 Nov" in page

    failed = records.start_run(conn, "SCHEDULE", "", False, NOW, feed="DOCS")
    records.end_run(conn, failed, "FAILED", "Fixture failed")
    page = client.get("/today").text
    assert 'id="stale-banner" class="stale crit"' in page
    assert "Run failed · snapshot from Mon 23 Nov" in page
    assert "1 feed failed" in page


def test_project_my_work_saves_both_fields_and_rolls_back_invalid_login(client, conn):
    project = hand.create_project(conn, "FIXTURE", "Fixture project")
    hand.set_project_team(conn, project, "First person\nSecond person")
    first, second = hand.project_team_details(conn, project)
    back = client.get("/settings/project?p=FIXTURE").text
    assert back.index('id="my-work"') < back.index("Edit project")
    assert back.count('action="/p/FIXTURE/my-work"') == 1

    response = post(client, "/p/FIXTURE/my-work", {
        "owner_person_id": str(first["id"]), "person_id": str(first["id"]), "github_login": "first-fixture",
    })
    assert "My work settings saved." in response.text
    assert hand.get_project(conn, "FIXTURE")["owner_person_id"] == first["id"]
    assert hand.person_with_github(conn, first["id"])["github_login"] == "first-fixture"

    response = post(client, "/p/FIXTURE/my-work", {
        "owner_person_id": str(second["id"]), "person_id": str(second["id"]), "github_login": "first-fixture",
    })
    assert "already belongs to First person" in response.text
    assert hand.get_project(conn, "FIXTURE")["owner_person_id"] == first["id"]
