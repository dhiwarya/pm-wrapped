"""Checks for shared presentation helpers and template classes."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
from string import ascii_lowercase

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


def test_problem_groups_replace_references_urls_and_numbers():
    problems = [
        {"stage": "ST-4", "adapter": "fixture", "reason": "Missing example/alpha#14 at https://example.test/a: line 86"},
        {"stage": "ST-4", "adapter": "fixture", "reason": "Missing demo/beta#9 at HTTP://example.test/b: line 103"},
        {"stage": "ST-5", "adapter": "fixture", "reason": "Missing demo/beta#9 at HTTP://example.test/b: line 103"},
        {"stage": "ST-4", "adapter": "other", "reason": "Missing demo/beta#9 at HTTP://example.test/b: line 103"},
        {"stage": "ST-4", "adapter": "fixture", "reason": "Ignored demo/beta#9 at HTTP://example.test/b: line 103"},
    ]
    groups = present.group_problems(problems)
    assert [(g["stage"], g["adapter"], len(g["items"])) for g in groups] == [
        ("ST-4", "fixture", 2), ("ST-5", "fixture", 1), ("ST-4", "other", 1), ("ST-4", "fixture", 1),
    ]
    assert groups[0]["label"] == "Missing [item] at [URL] line [number]"
    assert groups[0]["items"] == problems[:2]
    assert present.group_problems([]) == []


def test_digest_inline_allows_only_safe_formatting():
    text = """<script> **bold** *italic* _more_ `<b>&` [site](https://example.test/a(b)?q=one&v=2)
[unsafe](javascript:alert(1)) [data](data:text/html,hi) [relative](/path) [bad](https://)"""
    rendered = present.digest_inline(text)
    assert rendered.startswith("&lt;script&gt; <strong>bold</strong> <em>italic</em> <em>more</em> <code>&lt;b&gt;&amp;</code>")
    assert '<a href="https://example.test/a(b)?q=one&amp;v=2" rel="noreferrer noopener">site</a>' in rendered
    assert rendered.count("<a ") == 1
    assert present.digest_inline('[go](https://example.test/"onload=alert(1))').count('"') == 4
    assert present.digest_inline('[go](https://example.test\\name)') == '[go](https://example.test\\name)'


def test_digest_sections_keep_notes_and_consecutive_merges():
    text = ("PMD digest · 2026-11-24\n\nFixture project\n41 PRs merged\n"
            "Merged PR #1 · **One**\nMerged PR #2 · `Two`\nA note\nSecond line\n\n"
            "Another paragraph\n\nRun summary\n1 source read · 2 problems\nModel facts\nProblem A\nProblem B")
    _, project, run = present.digest_sections(text, ["Fixture project"])
    assert project["blocks"] == [
        ("note", "41 PRs merged"), ("merged", ["Merged PR #1 · <strong>One</strong>", "Merged PR #2 · <code>Two</code>"]),
        ("note", "A note\nSecond line"), ("note", "Another paragraph"),
    ]
    assert run["blocks"][-1] == ("problems", ["Problem A", "Problem B"])
    assert present.digest_sections("") == []


def test_only_known_tokens_can_wrap_anywhere():
    css = (WEB / "static" / "pmd.css").read_text()
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    selectors = [selector.strip() for selector, body in rules if re.search(r"overflow-wrap\s*:\s*anywhere\b", body)]
    assert selectors and all(not re.search(r"\b(?:body|tile|table|td|th)\b", selector) for selector in selectors)
    assert re.search(r"\bbody\s*\{[^}]*overflow-wrap:\s*break-word", css)
    assert re.search(r"\.units-table tr > :first-child\s*\{[^}]*min-width:\s*240px", css)
    assert re.search(r"\.units-table \.lead\s*\{[^}]*min-width:\s*90px", css)
    assert re.search(r"\.table tr > :first-child\s*\{[^}]*position:\s*sticky", css)
    assert re.search(r"\.clamp-two\s*\{[^}]*-webkit-line-clamp:\s*2", css)


@pytest.fixture
def layout_stress(conn, monkeypatch):
    import json
    from types import SimpleNamespace

    from .test_work_web import save_item

    name = "ledger-reconciliation-orchestration-service"
    note = ("This fixture status describes validation across several handoffs. " * 5)[:300]
    title = ("Review a fixture spanning multiple work streams and confirm the fallback behaviour. " * 3)[:200]
    repo = "layout-fixtures/" + "repository-with-a-long-name-for-stress-" + "x" * 21
    assert (len(note), len(title), len(repo.split("/")[1])) == (300, 200, 60)
    project = hand.create_project(conn, "STRESS", "Long Project Name for a Dashboard Layout Fixture")
    source = hand.add_source(conn, project, f"https://github.com/{repo}", key="layout")
    team = "Name,GitHub username\n" + "\n".join(f"Fixture Person {n:02d},fixture-user-{n:02d}" for n in range(23))
    hand.set_project_team(conn, project, team)
    owner = hand.project_team_details(conn, project)[0]["id"]
    hand.set_setting(conn, "owner_person_id", str(owner))
    run = records.start_run(conn, "SCHEDULE", "", True, NOW, feed="DOCS")
    snapshot = records.new_snapshot(conn, run, NOW)
    stages = [SimpleNamespace(key=f"stage-{i}", label=f"Stage {i}") for i in range(1, 19)]
    monkeypatch.setattr(present, "STAGES", stages)
    for n in range(1, 19):
        unit = f"{name}-{n:02d}"
        base = {"snapshot_id": snapshot, "project_id": project, "src_path": "fixture.md"}
        records.insert(conn, "fact", dict(base, subject_type="UNIT", subject_key=unit, kind="unit.exists"))
        records.insert(conn, "unit_state", dict(base, unit=unit, status=note, lead_raw="Fixture Person 00"))
        for stage in stages:
            records.insert(conn, "unit_stage_state", dict(base, unit=unit, stage=stage.key, state="APPROVED"))
    for n in range(1, 21):
        gate = hand.create_gate(conn, project, f"G{n:02d}", f"Readiness review for {name}",
                                "2026-11-20" if n <= 4 else "2026-11-30")
        hand.create_item(conn, gate, "The fixture documents evidence for all project handoffs.")
        records.insert(conn, "proposal", {"snapshot_id": snapshot, "gate_id": gate, "value": "AT_RISK",
                                          "floor": "ON_TRACK", "floor_rule": "DAYS", "produced_by": "RULES", "reasons": "[]"})
    for n in range(245):
        records.add_problem(conn, run_id=run, stage="ST-4", adapter="fixture", path="fixture.md", line=n,
                            reason=f"Reference to an item outside the saved answers: {repo}#{n}")
    records.end_run(conn, run, "PARTIAL")
    records.publish(conn, snapshot)

    save_item(conn, source, "PR", 42, title, "WAITING_REVIEW",
              author_raw="fixture-user-00")
    day = NOW.date().isoformat()
    merges = [dict(project_id=project, grp="pr_state", kind="PR", change="CHANGED", subject_key=str(n),
                   old=json.dumps({"state": "OPEN"}), new=json.dumps({"state": "MERGED", "title": title}))
              for n in range(1, 42)]
    digest = "\n".join([f"PMD digest · {day}", "", "My work", "Fixture digest body marker", "",
                        "Long Project Name for a Dashboard Layout Fixture", "41 PRs merged",
                        *(f"Merged PR #{n} · {title}" for n in range(1, 42)),
                        "\n".join(["A multi-line fixture note with **emphasis**."] * 12)])
    records.insert(conn, "digest", {"snapshot_id": snapshot, "day": day, "text": digest, "cards": "[]",
                                  "changes": json.dumps(merges)})
    return SimpleNamespace(run=run, name=name, note=note, title=title, repo=repo, day=day)


def test_stress_layout_uses_compact_tables_grouped_lists_and_disclosures(client, layout_stress):
    fixture = layout_stress
    def get(path):
        response = client.get(path + ("&" if "?" in path else "?") + "p=STRESS")
        assert response.status_code == 200
        return response.text

    units = get("/units")
    assert 'class="table-scroll units-matrix"' in units and 'class="table units-table"' in units
    assert '<main class="wrap wide-matrix">' in units and 'data-many-stages' in units
    assert '<main class="wrap wide-matrix">' in get("/timeline")
    assert units.count('scope="col" class="stage"') == 18
    assert 'class="group units-list"' in units
    assert units.count(f'class="d clamp-two" title="{fixture.note}"') == 36
    assert units.count(f"<strong>{fixture.name}-") == 36

    pulls = get("/work/pulls")
    assert 'class="group work-list"' in pulls
    assert f'class="t clamp-two">{fixture.title}' in pulls and fixture.repo.split("/")[1] in pulls

    people = get("/people")
    assert 'class="group people-list"' in people
    assert people.count('class="row person-summary"') == 23 and "@fixture-user-00" in people
    general = get("/settings/general")
    assert general.count('class="row person-edit-summary"') == 23 and "Add person" in general

    schedules = get("/settings/schedules")
    assert 'class="table feeds group"' in schedules
    feed_body = schedules.split('<tbody role="rowgroup">', 1)[1].split("</tbody>", 1)[0]
    feed_rows = re.findall(r'<tr role="row"[^>]*>(.*?)</tr>', feed_body, re.S)
    assert len(feed_rows) == len(present.FEED_INFO)
    assert all(len(re.findall(r'<th scope="row"|<td\b', row)) == 6 for row in feed_rows)
    last_run = next(cell for cell in re.findall(r'<td class="feed-last"[^>]*>(.*?)</td>', schedules, re.S)
                    if f'/runs/{fixture.run}' in cell)
    assert "245 problems" in last_run and "PARTIAL" in last_run and "Open run" in last_run
    assert "Reference to an item outside" not in schedules
    run = get(f"/runs/{fixture.run}")
    group = run.split('<details class="problem-more"', 1)
    assert "outside the saved answers: [item] · 245" in group[0]
    assert group[0].count(f"{fixture.repo}#") == 20
    assert "Show all 245" in group[1]

    today = get("/today")
    assert "20 need your call." in today
    assert "Open digest" in today and f"/changes/{fixture.day}" in today
    assert "Fixture digest body marker" not in today and "Merged PR #1" not in today
    assert "+ 17 more" in today
    changes = get("/changes")
    assert "41 changes" in changes and "Fixture digest body marker" not in changes
    day = get(f"/changes/{fixture.day}")
    teaser, disclosure = day.split("Show all 41", 1)
    assert teaser.count("Merged PR #") == 8 and disclosure.count("Merged PR #") == 33
    assert "data-expand-note" in day and "<strong>emphasis</strong>" in day
    assert "20 gates need your call · STRESS" in get("/")
    assert "Show 4 earlier gates" in get("/settings/project?tab=gates")


def test_run_history_and_detail_limit_initial_lists(client, conn):
    project = hand.create_project(conn, "FIXTURE", "Run fixture")
    source = hand.add_source(conn, project, "https://github.com/example-fixtures/layout")
    for minutes_ago in reversed(range(50)):
        run = records.start_run(conn, "SCHEDULE", "", True, NOW - timedelta(minutes=minutes_ago), feed="DOCS")
        records.end_run(conn, run, "OK")
    snapshot = records.new_snapshot(conn, run, NOW)
    for i in range(288):
        records.insert(conn, "blocker", {"snapshot_id": snapshot, "project_id": project, "kind": "UNIT_BLOCKED",
                       "subject_type": "UNIT", "subject_key": f"fixture-{i}", "detail": f"Fixture blocker {i}",
                       "since": NOW.isoformat(), "src_path": "fixture.md"})
    for i in range(22):
        records.add_source_read(conn, run_id=run, source_id=source, branch=f"fixture-branch-{i}", ok=True)
    for i in range(23):
        records.insert(conn, "model_read", {"run_id": run, "project_id": project, "stage": "ST-4",
                       "provider": "none", "seconds": i, "cost": 0})
    for letter in ascii_lowercase[:21]:
        records.add_problem(conn, run_id=run, stage="ST-4", adapter="fixture", reason=f"Fixture problem {letter}")
    records.publish(conn, snapshot)

    history = client.get("/settings/schedules")
    assert history.status_code == 200
    recent, older = history.text.split('<details class="run-more">', 1)
    assert recent.count('class="run-head row"') == 10
    assert "Show all 50 runs" in older and older.count('class="run-head row"') == 40
    run_links = re.findall(r'Open (?:run|snapshot) \d+', recent + older)
    assert run_links == [f"Open snapshot {snapshot}", *(f"Open run {i}" for i in range(run - 1, run - 50, -1))]

    detail = client.get(f"/runs/{run}")
    assert detail.status_code == 200
    sections = re.split(r'<h3[^>]*>(?:Commits read|Problems · 21|Model activity|Blockers recorded by this run)</h3>', detail.text)
    assert len(sections) == 5
    for section, marker, total in zip(sections[1:],
            ("fixture-branch-", 'class="problem-group"', "Prose · No model call", "Fixture blocker "), (22, 21, 23, 288)):
        preview, remainder = section.split('<details class="run-more">', 1)
        assert preview.count(marker) == 20
        assert f"Show all {total}</summary>" in remainder and remainder.count(marker) == total - 20


def test_project_my_work_can_add_an_outside_person_atomically(client, conn):
    project = hand.create_project(conn, "EMPTY", "No team fixture")
    former = hand.add_person(conn, "Other fixture")
    member = hand.add_person(conn, "Outside fixture")
    hand.set_github_login(conn, former, "used-fixture")
    hand.set_github_login(conn, member, "outside-fixture")
    page = client.get("/settings/project?p=EMPTY").text
    assert 'optgroup label="Other people"' in page and 'data-login="outside-fixture"' in page

    fields = {"owner_person_id": str(member), "person_id": str(member)}
    failed = post(client, "/p/EMPTY/my-work", dict(fields, github_login="used-fixture"))
    assert "already belongs to Other fixture" in failed.text and not hand.project_team(conn, project)
    assert hand.get_project(conn, "EMPTY")["owner_person_id"] is None

    saved = post(client, "/p/EMPTY/my-work", dict(fields, github_login="edited-fixture"))
    assert "My work settings saved." in saved.text
    assert hand.project_team(conn, project) == ["Outside fixture"]
    assert hand.get_project(conn, "EMPTY")["owner_person_id"] == member
    assert 'name="github_login" value="edited-fixture"' in saved.text
