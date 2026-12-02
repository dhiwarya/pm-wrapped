import json
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest

from pmd.data import hand, run as records, work

from .conftest import NOW, post


def test_merge_repoints_people_in_every_table_and_both_snapshots(conn):
    keep = hand.add_person(conn, "Vireo Fenn")
    remove = hand.add_person(conn, "Vireo Marsh")
    project = hand.create_project(conn, "POND", "Pond fixture")
    blank_role = hand.create_project(conn, "REED", "Reed fixture")
    removed_only = hand.create_project(conn, "GLEN", "Glen fixture")
    conn.executemany("INSERT INTO project_person(project_id, person_id, role) VALUES (?, ?, ?)", [
        (project, keep, "Lead"), (project, remove, "Reviewer"),
        (blank_role, keep, ""), (blank_role, remove, "Designer"), (removed_only, remove, "Tester"),
    ])
    hand.set_project_owner(conn, project, str(remove))
    hand.set_setting(conn, "owner_person_id", f"0{remove}")
    hand.set_setting(conn, "other_fixture", str(remove))
    hand.set_github_login(conn, remove, "vireo-marsh-fixture")
    hand.add_alias(conn, remove, "GIT", "marsh@fixture.invalid")
    hand.add_alias(conn, keep, "WBS", "Éclat")
    hand.add_alias(conn, remove, "WBS", "éCLAT")
    hand.create_task(conn, project, "H1", title="Hand fixture", owner="Vireo Marsh")
    source = hand.add_source(conn, project, "/invented/pond")
    run_id = records.start_run(conn, "HAND", "", False, NOW)
    snapshots = [records.new_snapshot(conn, run_id, NOW) for _ in range(2)]
    for snapshot in snapshots:
        fields = {"snapshot_id": snapshot, "project_id": project, "src_url": "https://fixture.invalid/pond"}
        records.insert(conn, "unit_state", dict(fields, unit="Water", lead_person_id=remove))
        records.insert(conn, "task_state", dict(fields, key="S1", owner_person_id=remove))
        records.insert(conn, "pr_state", dict(fields, source_id=source, number=1, state="OPEN", author_person_id=remove))
        records.insert(conn, "review_state", dict(fields, source_id=source, pr_number=1, state="PENDING",
                                                reviewer_raw="Fixture reviewer", reviewer_person_id=remove))
        records.insert(conn, "blocker", dict(fields, kind="TASK_LATE", subject_type="TASK", subject_key="S1",
                                            since="2026-11-20", person_id=remove))
    details = {"reviewers": [dict(row) for row in conn.execute("SELECT * FROM review_state ORDER BY id")],
               "closing_pr": {"number": remove}}
    item_id = conn.execute("""INSERT INTO work_item(source_id, kind, number, github_state, state, turn, turn_person_id,
        first_seen_at, changed_at, checked_at, details) VALUES (?, 'PR', 1, 'OPEN', 'IDLE', 'REVIEWER', ?, '', '', '', ?)""",
                           (source, remove, json.dumps(details))).lastrowid
    conn.execute("INSERT INTO work_event(work_item_id, github_id, kind, actor_person_id, at) VALUES (?, ?, 'REVIEW', ?, '')",
                 (item_id, "review:fixture", remove))

    before = list(conn.iterdump())
    preview = hand.merge_preview(conn, keep, remove)
    assert list(conn.iterdump()) == before
    assert hand.merge_people(conn, keep, remove) == preview == {
        "aliases_moved": 2, "name_saved_as_alias": True, "memberships": 3,
        "references": {"project": 1, "setting": 1, "hand_task": 1, "unit_state": 2, "task_state": 2, "pr_state": 2,
                       "review_state": 2, "blocker": 2, "work_item": 3, "work_event": 1},
    }
    assert [row["id"] for row in hand.list_people(conn)] == [keep]
    assert work.owner_person_id(conn, project) == keep
    assert hand.get_setting(conn, "owner_person_id") == str(keep)
    assert hand.get_setting(conn, "other_fixture") == str(remove)
    assert conn.execute("SELECT owner_person_id FROM hand_task").fetchone()[0] == keep
    assert conn.execute("SELECT actor_person_id FROM work_event").fetchone()[0] == keep
    item = conn.execute("SELECT turn_person_id, details FROM work_item WHERE id = ?", (item_id,)).fetchone()
    assert item["turn_person_id"] == keep
    assert json.loads(item["details"]) == dict(details, reviewers=[dict(r, reviewer_person_id=keep) for r in details["reviewers"]])
    for table, column in (("unit_state", "lead_person_id"), ("task_state", "owner_person_id"), ("pr_state", "author_person_id"),
                          ("review_state", "reviewer_person_id"), ("blocker", "person_id")):
        assert [tuple(row) for row in conn.execute(f"SELECT snapshot_id, {column} FROM {table} ORDER BY snapshot_id")] == [
            (snapshot, keep) for snapshot in snapshots
        ]
    assert {tuple(row) for row in conn.execute("SELECT project_id, person_id, role FROM project_person")} == {
        (project, keep, "Lead"), (blank_role, keep, "Designer"), (removed_only, keep, "Tester"),
    }
    assert {tuple(row) for row in conn.execute("SELECT person_id, kind, value FROM person_alias")} == {
        (keep, "GITHUB", "vireo-marsh-fixture"), (keep, "GIT", "marsh@fixture.invalid"),
        (keep, "WBS", "Éclat"), (keep, "DOC", "Vireo Marsh"),
    }
    assert records.people_index(conn)["vireo marsh"] == keep
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("names, saved_alias", [(('Oriole Vale', 'Oriole Bay'), "Oriole Bay"), (('Òlune', 'òlune'), None)])
def test_merge_skips_a_redundant_display_name_alias(conn, names, saved_alias):
    keep = hand.add_person(conn, names[0])
    remove = hand.add_person(conn, names[1])
    if saved_alias:
        hand.add_alias(conn, remove, "WBS", saved_alias.upper())
    assert not hand.merge_people(conn, keep, remove)["name_saved_as_alias"]
    assert [tuple(row) for row in conn.execute("SELECT kind, value FROM person_alias")] == (
        [("WBS", saved_alias.upper())] if saved_alias else []
    )


def test_merge_accepts_legacy_spellings_of_the_same_github_username(conn):
    keep = hand.add_person(conn, "Celandine Vale")
    remove = hand.add_person(conn, "Celandine Bay")
    hand.set_github_login(conn, keep, "cel-fixture")
    hand.add_alias(conn, remove, "GITHUB", "@CEL-FIXTURE")
    assert hand.merge_people(conn, keep, remove)["aliases_moved"] == 0
    assert [row[0] for row in conn.execute("SELECT value FROM person_alias WHERE kind = 'GITHUB'")] == ["cel-fixture"]


@pytest.mark.parametrize("case", ["same", "missing_keep", "missing_remove", "github"])
def test_merge_refusals_match_preview_and_leave_data_unchanged(conn, case):
    keep = hand.add_person(conn, "Mirel Fen")
    remove = hand.add_person(conn, "Mirel Tarn")
    if case == "same":
        remove, error = keep, "Choose two different people."
    elif case == "github":
        hand.set_github_login(conn, keep, "fen-fixture")
        hand.set_github_login(conn, remove, "tarn-fixture")
        error = "Both have a GitHub username (fen-fixture, tarn-fixture). Clear one first."
    else:
        keep, remove = (999, remove) if case == "missing_keep" else (keep, 999)
        error = "One of these people no longer exists."
    before = list(conn.iterdump())
    assert hand.merge_preview(conn, keep, remove) == error
    with pytest.raises(hand.InputError) as exc:
        hand.merge_people(conn, keep, remove)
    assert str(exc.value) == error
    assert list(conn.iterdump()) == before


def test_merge_rolls_back_if_deleting_the_person_fails(conn):
    keep = hand.add_person(conn, "Sable Mere")
    remove = hand.add_person(conn, "Sable Shore")
    project = hand.create_project(conn, "WEIR", "Weir fixture")
    hand.create_task(conn, project, "T1", title="Fixture", owner="Sable Shore")
    hand.set_setting(conn, "owner_person_id", str(remove))
    conn.execute("CREATE TRIGGER refuse_delete BEFORE DELETE ON person BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    before = list(conn.iterdump())
    with pytest.raises(sqlite3.IntegrityError, match="fixture"):
        hand.merge_people(conn, keep, remove)
    assert list(conn.iterdump()) == before


def test_suggestions_use_name_tokens_and_rank_github_references_then_id(conn):
    from_git = hand.add_person(conn, "Caper")
    from_doc = hand.add_person(conn, "Lilac")
    from_wbs = hand.add_person(conn, "Sorrel")
    with_github = hand.add_person(conn, "Quill")
    hand.add_alias(conn, from_git, "GIT", "Vetch-QUILL_Fenn@meadow.invalid")
    hand.add_alias(conn, from_doc, "DOC", "QUILL.dale")
    hand.add_alias(conn, from_wbs, "WBS", "Quill cove")
    hand.set_github_login(conn, with_github, "juniper-fixture")
    for name in ("Juniper", "Meadow Invalid", "Qi Pepper", "Qi Poppy"):
        hand.add_person(conn, name)
    project = hand.create_project(conn, "BANK", "Bank fixture")
    hand.create_task(conn, project, "C1", title="Fixture", owner="Caper")

    ref_first = hand.add_person(conn, "Mirel Quartz")
    ref_most = hand.add_person(conn, "Mirel Slate")
    hand.create_task(conn, project, "M1", title="Fixture", owner="Mirel Slate")
    tie_first = hand.add_person(conn, "Tambrin Ember")
    tie_second = hand.add_person(conn, "Tambrin Cloud")
    before = list(conn.iterdump())
    suggestions = hand.suggest_duplicates(conn)
    assert suggestions == hand.suggest_duplicates(conn)
    assert list(conn.iterdump()) == before
    assert [(group["keep"]["id"], [p["id"] for p in group["remove"]]) for group in suggestions] == [
        (with_github, [from_git, from_doc, from_wbs]), (ref_most, [ref_first]), (tie_first, [tie_second]),
    ]

    hand.dismiss_duplicates(conn, [from_doc, with_github])
    groups = [{group["keep"]["id"], *(p["id"] for p in group["remove"])} for group in hand.suggest_duplicates(conn)]
    assert not any({from_doc, with_github} <= group for group in groups)
    assert {with_github, from_git, from_wbs} in groups
    assert {from_doc, from_git, from_wbs} in groups


def test_merge_routes_show_preview_and_swap_and_apply_only_on_post(client, conn):
    keep = hand.add_person(conn, "Briar")
    remove = hand.add_person(conn, "Briar Mere")
    hand.set_github_login(conn, keep, "briar-fixture")
    hand.add_alias(conn, remove, "DOC", "Hill Briar")
    project = hand.create_project(conn, "MERE", "Mere fixture")
    hand.set_project_team(conn, project, "Briar Mere")
    hand.set_project_owner(conn, project, str(remove))
    url = f"/settings/people/merge?keep={keep}&remove={remove}"
    swapped = f"/settings/people/merge?keep={remove}&remove={keep}"
    settings = client.get("/settings/general").text
    assert settings.index("Possible duplicates") < settings.index(f'id="person-{keep}"')
    assert f'href="{url.replace("&", "&amp;")}"' in settings
    assert "Not the same" in settings and "Review merge" in settings and "Merge into…" in settings

    preview = client.get(url)
    assert preview.status_code == 200
    for text in ("Briar", "Briar Mere", "@briar-fixture", "Hill Briar", "Mere fixture", "Project owners",
                 "This can't be undone. PM Dash keeps a daily backup.", "/settings/general#people", ">Merge</button>"):
        assert text in preview.text
    assert f'href="{swapped.replace("&", "&amp;")}"' in preview.text
    reversed_preview = client.get(swapped)
    assert reversed_preview.status_code == 200
    assert f'name="keep" value="{remove}"' in reversed_preview.text
    assert f'href="{url.replace("&", "&amp;")}"' in reversed_preview.text
    assert len(hand.list_people(conn)) == 2

    response = post(client, "/settings/people/merge", {"keep": keep, "remove": remove}, follow_redirects=False)
    assert response.status_code == 303
    location = urlsplit(response.headers["location"])
    assert (location.path, location.fragment) == ("/settings/general", "people")
    assert parse_qs(location.query)["msg"] == ["Merged Briar Mere into Briar · 1 references updated."]
    assert [row["id"] for row in hand.list_people(conn)] == [keep]
    assert hand.add_person(conn, "Spruce") > remove
    assert "no longer exists" in client.get(url).text


def test_refused_merge_has_no_merge_button_and_post_cannot_bypass_checks(client, conn):
    keep = hand.add_person(conn, "Lark Thicket")
    remove = hand.add_person(conn, "Lark Hollow")
    hand.set_github_login(conn, keep, "lark-thicket-fixture")
    hand.set_github_login(conn, remove, "lark-hollow-fixture")
    error = "Both have a GitHub username (lark-thicket-fixture, lark-hollow-fixture). Clear one first."
    preview = client.get(f"/settings/people/merge?keep={keep}&remove={remove}")
    assert preview.status_code == 200
    assert error in preview.text
    assert ">Merge</button>" not in preview.text
    assert "Cancel" in preview.text
    response = post(client, "/settings/people/merge", {"keep": keep, "remove": remove})
    assert error in response.text
    assert len(hand.list_people(conn)) == 2


def test_dismissing_a_group_stores_every_sorted_pair_and_hides_it(client, conn):
    a, b, c = [hand.add_person(conn, name) for name in ("Siskin", "Siskin Hollow", "Siskin Brook")]
    hand.set_github_login(conn, c, "siskin-fixture")
    assert "Possible duplicates" in client.get("/settings/general").text
    for _ in range(2):
        response = post(client, "/settings/people/not-duplicate", {"people": f"{c},{a},{b}"})
        assert response.status_code == 200
        assert "Possible duplicates" not in response.text
    assert [tuple(row) for row in conn.execute("SELECT a, b FROM person_not_duplicate ORDER BY a, b")] == [(a, b), (a, c), (b, c)]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO person_not_duplicate(a, b) VALUES (?, ?)", (c, a))
    hand.merge_people(conn, c, a)
    assert [tuple(row) for row in conn.execute("SELECT a, b FROM person_not_duplicate")] == [(b, c)]
    assert not hand.suggest_duplicates(conn)
