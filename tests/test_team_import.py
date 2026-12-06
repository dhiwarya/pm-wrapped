"""Team templates, imports and project owner settings."""

from contextlib import closing
from importlib.resources import files
import json
from pathlib import Path

import pytest

from pmd.adapters import wbs
from pmd.data import db, hand, run, work
from pmd.data.people_import import parse_people
from pmd.run.controller import _match_people

from .conftest import post

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"


def test_templates_import_and_match_the_packaged_copies(client, conn):
    for name in ("people.md", "people.csv", "wbs.csv", "README.md"):
        path = TEMPLATES / name
        assert files("pmd.web").joinpath("static", "templates", name).read_bytes() == path.read_bytes()
        if name != "README.md":
            response = client.get(f"/templates/{name}")
            assert response.status_code == 200 and response.content == path.read_bytes()
            assert response.headers["content-disposition"] == f'attachment; filename="{name}"'
    assert client.get("/templates/missing.md").status_code == 404

    project = hand.create_project(conn, "TPL", "Template fixture")
    for name in ("people.md", "people.csv"):
        roster, errors = parse_people((TEMPLATES / name).read_text())
        assert not errors
        assert [(row.name, row.github, row.role, row.other_names) for row in roster] == [
            ("Alex Chen", "alexchen-example", "Developer", ("A. Chen", "Chen Alex")),
            ("Sam Rivera", "samrivera-example", "Reviewer", ("S. Rivera",)),
        ]
        hand.set_project_team(conn, project, (TEMPLATES / name).read_text())
    template = (TEMPLATES / "wbs.csv").read_text()
    header, rows = wbs.read_rows(template)
    mapping = wbs.guess_mapping(header, rows)
    assert tuple(header) == tuple(field for field in wbs.FIELDS if field != "part")
    assert mapping["columns"] == dict(zip(header, header))
    assert wbs.preview(template, mapping) == {"rows": 4, "problems": []}
    alex = hand.project_team_details(conn, project)[0]["id"]
    result = wbs.extract(TEMPLATES, "wbs.csv", json.dumps(mapping), source_id=0, commit="", project_id=project,
                         snapshot_id=0, gate_keys={"G1", "G2"})
    result.rows["task_state"][0]["owner_raw"] = "@AlexChen-example"
    _match_people(conn, result, 0, project)
    assert result.rows["task_state"][0]["owner_person_id"] == alex
    assert run.people_index(conn)["a. chen"] == run.people_index(conn)["alexchen-example"] == alex


@pytest.mark.parametrize(("source", "lines"), [
    ("Intro\n\n| NAME | GitHub Login | Aliases |\n| --- | --- | --- |\n| Alex Chen | bad--login | A. Chen |\n| Sam Rivera |", [5, 6]),
    ('"Na me",Login,Alias\nAlex Chen,bad_,A. Chen\nSam Rivera\n,good-name,', [2, 3, 4]),
])
def test_import_reports_errors_per_line_without_changing_the_team(conn, source, lines):
    project = hand.create_project(conn, "TPL", "Template fixture")
    hand.set_project_team(conn, project, "Existing person")
    _, errors = parse_people(source)
    assert [int(error.split()[1].rstrip(":")) for error in errors] == lines
    with pytest.raises(hand.TeamImportError) as raised:
        hand.set_project_team(conn, project, source)
    assert raised.value.errors == errors
    assert hand.project_team(conn, project) == ["Existing person"]
    assert len(hand.list_people(conn)) == 1


def test_login_validation_case_and_import_clash_roll_back(conn):
    project = hand.create_project(conn, "TPL", "Template fixture")
    alex = hand.add_person(conn, "Alex Chen")
    hand.set_github_login(conn, alex, " @Alex-example ")
    hand.add_alias(conn, alex, "GITHUB", "alex-legacy")
    hand.set_github_login(conn, alex, "ALEX-example")
    assert [r[0] for r in conn.execute("SELECT value FROM person_alias")] == ["ALEX-example"]
    with pytest.raises(hand.InputError, match="valid GitHub username"):
        hand.set_github_login(conn, alex, "bad-")
    with pytest.raises(hand.TeamImportError, match=r"Line 3: .*Alex Chen"):
        hand.set_project_team(conn, project, "name,github\nNew person,new-example\nSam Rivera,alex-example")
    assert hand.project_team(conn, project) == []
    assert [p["id"] for p in hand.list_people(conn)] == [alex]
    hand.set_github_login(conn, alex, " ")
    assert not conn.execute("SELECT 1 FROM person_alias").fetchone()


def test_team_file_upload_and_project_owner_forms(client, conn, monkeypatch):
    spawned = []
    monkeypatch.setattr(client.app.state, "spawn", spawned.append)
    new = client.get("/projects/new").text
    assert "Download people.md template" in new and "Download wbs.csv template" in new
    bad = post(client, "/projects", {"key": "TPL", "sources": "https://github.com/example-fixtures/team"},
               files={"team_file": ("people.csv", b"name,github\nAlex Chen,bad--name\n,good-name")})
    assert bad.status_code == 422
    assert [line.split(":")[0] for line in bad.json()["team_errors"]] == ["Line 2", "Line 3"]
    assert hand.get_project(conn, "TPL") is None and not spawned
    good = post(client, "/projects", {"key": "TPL", "sources": "https://github.com/example-fixtures/team"},
                files={"team_file": ("people.md", (TEMPLATES / "people.md").read_bytes())})
    assert good.status_code == 200
    assert spawned == [["onboard", "--project", "TPL"]]
    project = hand.get_project(conn, "TPL")["id"]
    alex, sam = [member["id"] for member in hand.project_team_details(conn, project)]
    outsider = hand.add_person(conn, "Outside fixture")
    hand.set_setting(conn, "owner_person_id", str(outsider))

    overview = client.get("/settings/project?p=TPL").text
    assert "My work tracks" in overview and "Default (Outside fixture)" in overview
    assert 'value="%d" selected' % alex not in overview
    outside = post(client, "/p/TPL/my-work", {"owner_person_id": str(outsider)})
    assert "My work settings saved." in outside.text
    assert hand.get_project(conn, "TPL")["owner_person_id"] == outsider
    assert outsider in {member["id"] for member in hand.project_team_details(conn, project)}

    selected = post(client, "/p/TPL/my-work", {"owner_person_id": str(alex)})
    assert 'value="%d" selected' % alex in selected.text and "alexchen-example" in selected.text
    post(client, "/p/TPL/my-work", {"person_id": str(alex), "github_login": "@Alex-New"})
    assert work.owner_logins(conn, project) == ({"alex-new"}, "")
    general = client.get("/settings/general").text
    assert "Default My work person (used when a project has none)" in general
    assert "Alex-New" in general and hand.get_project(conn, "TPL")["name"] in general
    failed = post(client, f"/settings/people/{sam}", {"name": "Renamed fixture", "github_login": "alex-new"})
    assert "already belongs to Alex Chen" in failed.text
    assert hand.person_with_github(conn, sam)["display_name"] == "Sam Rivera"
    post(client, f"/settings/people/{sam}", {"name": "Renamed fixture", "github_login": "Sam-New"})
    sam_row = hand.person_with_github(conn, sam)
    assert (sam_row["display_name"], sam_row["github_login"]) == ("Renamed fixture", "Sam-New")

    sources = client.get("/settings/project?p=TPL&tab=sources").text
    assert "Developer" in sources and "Alex-New" in sources and "Sam-New" in sources
    post(client, "/p/TPL/onboard", {"action": "save-team", "team": "Renamed fixture"})
    assert hand.project_team(conn, project) == ["Renamed fixture"]
    assert hand.project_team_details(conn, project)[0]["role"] == "Reviewer"
    assert work.owner_person_id(conn, project) == outsider
    assert spawned == [["onboard", "--project", "TPL"]]


@pytest.mark.parametrize("global_id", ["1", "999"])
def test_migration_copies_only_an_existing_global_owner(global_id):
    with closing(db.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
        for migration in sorted(files("pmd.data.migrations").iterdir(), key=lambda path: path.name):
            if migration.name.endswith(".sql") and migration.name < "0010":
                conn.executescript(migration.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_version VALUES (?)", (int(migration.name[:4]),))
        conn.execute("INSERT INTO person(id, display_name) VALUES (1, 'Example owner')")
        conn.execute("INSERT INTO project(id, key, name, state) VALUES (1, 'P1', 'First fixture', 'ACTIVE'), "
                     "(2, 'P2', 'Second fixture', 'PAUSED')")
        conn.execute("INSERT INTO project_person(project_id, person_id) VALUES (1, 1)")
        conn.execute("INSERT INTO setting(key, value) VALUES ('owner_person_id', ?)", (global_id,))
        assert db.migrate(conn) == [10, 11, 12, 13, 14, 15, 16, 17, 18]
        assert [row[0] for row in conn.execute("SELECT owner_person_id FROM project ORDER BY id")] == [
            int(global_id) if global_id == "1" else None] * 2
        assert conn.execute("SELECT role FROM project_person").fetchone()[0] == ""
        conn.execute("DELETE FROM person WHERE id = 1")
        assert not conn.execute("SELECT 1 FROM project WHERE owner_person_id IS NOT NULL").fetchone()
