"""Adapters (Part 2 §8, §9). They read files and saved answers; no network, no database."""

import json
from hashlib import sha1
from pathlib import Path

from pmd.adapters import aidlc, github, wbs
from pmd.model import judge
from pmd.rules.compare import item_state
from pmd.rules.links import evidence_subjects

from .fixtures import aidlc_files, saved_pulls, write


def checkout(tmp_path) -> Path:
    root = tmp_path / "checkout"
    write(root, aidlc_files())
    return root


def facts(result, kind):
    return [r for r in result.rows.get("fact", []) if r["kind"] == kind]


def test_aidlc_reads_shapes_not_meaning(tmp_path):
    root = checkout(tmp_path)
    r = aidlc.extract(root, source_id=1, commit="abc", project_id=1, snapshot_id=1)
    stages = facts(r, "stage.status")
    assert [json.loads(f["value"])["checked"] for f in stages] == [True, True, False]
    status = {json.loads(f["value"])["key"]: json.loads(f["value"])["value"] for f in facts(r, "project.status_block")}
    assert status["Lifecycle Phase"] == "CONSTRUCTION"
    notes = facts(r, "note")
    assert [n["fact_date"] for n in notes] == ["2026-11-20", "2026-11-18", "2026-11-23"]  # out of order is fine
    assert all(n["src_path"] == aidlc.STATE_FILE and n["src_line_from"] for n in notes)
    present = {(s["unit"], s["stage"]) for s in r.rows["unit_stage_state"]}
    assert ("alpha", "code-generation") in present and ("beta", "functional-design") in present
    plan = json.loads(facts(r, "plan.steps")[0]["value"])
    assert plan == {"done": 2, "total": 3}
    assert any("scratch-notes" in p.path and "not known" in p.reason for p in r.problems)
    assert {f["subject_key"] for f in facts(r, "unit.exists")} == {"alpha", "beta"}


def test_dashboard_file(tmp_path):
    root = checkout(tmp_path)
    path = "aidlc-docs/construction/dashboard/dashboard-state.json"
    r, updated = aidlc.extract_dashboard(root, path, source_id=1, commit="abc", project_id=1, snapshot_id=1)
    assert updated == "2026-11-10T07:00:00Z"
    units = {u["unit"]: u for u in r.rows["unit_state"]}
    assert units["alpha"]["blocked"] == "" and units["beta"]["blocked"] == "waits for the contract review"
    approved = {(s["unit"], s["stage"]) for s in r.rows["unit_stage_state"] if s["state"] == "APPROVED"}
    assert approved == {("alpha", "functional-design"), ("alpha", "nfr-requirements")}
    assert units["alpha"]["src_line_from"]
    r2, _ = aidlc.extract_dashboard(root, "nope.json", source_id=1, commit="abc", project_id=1, snapshot_id=1)
    assert r2.problems and not r2.rows


def test_stage_of_text():
    assert aidlc.stage_of_text("In Progress: Code Generation").key == "code-generation"
    assert aidlc.stage_of_text("NFR Design").key == "nfr-design"
    assert aidlc.stage_of_text("Pending") is None


def test_wbs_mapping_guess_and_read(tmp_path):
    root = checkout(tmp_path)
    text = (root / "plan/wbs.csv").read_text()
    header, rows = wbs.read_rows(text)
    mapping = wbs.guess_mapping(header, rows)
    assert mapping["columns"]["key"] == "WBS No" and mapping["columns"]["gate"] == "Milestone"
    assert "part" not in mapping["columns"] and "date_placeholders" not in mapping and "depends_on_pattern" not in mapping
    assert mapping["status"]["In progress"] == "IN_PROGRESS" and "Someday" not in mapping["status"]
    r = wbs.extract(root, "plan/wbs.csv", json.dumps(mapping), source_id=1, commit="abc", project_id=1, snapshot_id=1, gate_keys={"G1"})
    tasks = {t["key"]: t for t in r.rows["task_state"]}
    assert tasks["1.001"]["status"] == "IN_PROGRESS" and tasks["1.001"]["finish"] == "2026-11-20"
    assert {key: task["depends_on"] for key, task in tasks.items()} == {"1.001": "", "1.002": "1.001", "1.003": "", "2.001": ""}
    assert tasks["2.001"]["gate_key"] == "" and tasks["2.001"]["status"] == ""
    assert [(p.line, p.reason) for p in r.problems] == [
        (5, "unknown gate key G9, task read with no gate for it"),
        (5, "status word 'Someday' is not in the mapping"),
    ]
    assert tasks["1.003"]["src_line_from"] == 4
    assert wbs.guess_mapping(["Name", "Email"], [["a", "b"]]) is None
    bad = wbs.extract(root, "plan/wbs.csv", json.dumps({"columns": {"key": "Nope"}}), source_id=1, commit="", project_id=1, snapshot_id=1, gate_keys=set())
    assert bad.problems and "header lacks" in bad.problems[0].reason


def test_wbs_numbered_parts_and_preview(tmp_path):
    text = (
        "wbs_number,part,title,gate,owner,start,finish,status,remaining\n"
        "4.010,1 of 3: examples,Write examples,G1,A,01/12/2026,07/12/2026,DONE,In the 5.005 group\n"
        "4.010,2  OF  3:,Run examples,G2,B,08/12/2026,18/12/2026,IN_PROGRESS,Not planned before 2027-01-31\n"
        "4.010,3 of 3,Review examples,G3,C,21/12/2026,TBC,NOT_STARTED,\n"
        "5.006,,Publish checklist,G3,A,,,NOT_STARTED,\n"
    )
    header, rows = wbs.read_rows(text)
    mapping = wbs.guess_mapping(header, rows)
    assert mapping["columns"]["key"] == "wbs_number" and mapping["columns"]["part"] == "part"
    assert len(set(mapping["columns"].values())) == len(mapping["columns"])
    assert wbs.preview(text, mapping) == {"rows": 4, "problems": []}

    text += "4.010,2 of 4: edited wording,Duplicate,G3,A,,,DONE,\n"
    write(tmp_path, {"WBS.csv": text})
    result = wbs.extract(tmp_path, "WBS.csv", json.dumps(mapping), source_id=1, commit="abc", project_id=1,
                         snapshot_id=1, gate_keys={"G1", "G2", "G3"})
    tasks = result.rows["task_state"]
    assert [(t["key"], t["gate_key"], t["start"], t["finish"], t["status"]) for t in tasks] == [
        ("4.010/1", "G1", "2026-12-01", "2026-12-07", "DONE"),
        ("4.010/2", "G2", "2026-12-08", "2026-12-18", "IN_PROGRESS"),
        ("4.010/3", "G3", "2026-12-21", "", "NOT_STARTED"),
        ("5.006", "G3", "", "", "NOT_STARTED"),
    ]
    assert [wbs.base_key(t["key"]) for t in tasks] == ["4.010", "4.010", "4.010", "5.006"]
    assert [t["remaining"] for t in tasks[:2]] == ["In the 5.005 group", "Not planned before 2027-01-31"]
    assert [(p.line, p.reason) for p in result.problems] == [(6, "duplicate key 4.010/2, first row used")]


def test_wbs_named_parts_hash_stably_and_keep_suffix_when_shortened(tmp_path):
    header = "key,part,title,gate,owner,start,finish,status\n"
    long_key = "X" * 70
    rows = ["4.010,Example   Cases,Write cases,G1,A,,,DONE\n",
            f"{long_key},1 of 2,Review cases,G1,A,,,DONE\n",
            f"{long_key},Example cases,Check cases,G1,A,,,DONE\n"]
    mapping = wbs.guess_mapping(*wbs.read_rows(header))
    suffix = "/p" + sha1(b"example cases").hexdigest()[:6]
    expected = {"Write cases": f"4.010{suffix}", "Review cases": long_key[:58] + "/1",
                "Check cases": long_key[:52] + suffix}
    for row_order in (rows, [rows[2], rows[1], rows[0].replace("Example   Cases", "  EXAMPLE cases  ")]):
        write(tmp_path, {"WBS.csv": header + "".join(row_order)})
        result = wbs.extract(tmp_path, "WBS.csv", json.dumps(mapping), source_id=1, commit="abc", project_id=1,
                             snapshot_id=1, gate_keys={"G1"})
        assert not result.problems
        assert {t["title"]: t["key"] for t in result.rows["task_state"]} == expected
    assert wbs.base_key(expected["Write cases"]) == "4.010"
    assert wbs.base_key("4.010/review") == "4.010/review"
    assert wbs.base_key("4.010/p12345g") == "4.010/p12345g"


def test_wbs_date_placeholders(tmp_path):
    text = (
        "key,title,gate,owner,start,finish,status\n"
        "X,Write examples,G1,A, TBC ,tbd,DONE\n"
        "Y,Run examples,G1,A,sometime,2026-12-18,DONE\n"
    )
    write(tmp_path, {"WBS.csv": text})
    mapping = wbs.guess_mapping(*wbs.read_rows(text))
    result = wbs.extract(tmp_path, "WBS.csv", json.dumps(mapping), source_id=1, commit="abc", project_id=1,
                         snapshot_id=1, gate_keys={"G1"})
    assert [(t["start"], t["finish"]) for t in result.rows["task_state"]] == [("", ""), ("", "2026-12-18")]
    assert [(p.line, p.reason) for p in result.problems] == [(3, "start 'sometime' is not a date in the form YYYY-MM-DD")]

    mapping["date_placeholders"] = [" Sometime "]
    assert wbs.preview(text, mapping) == {"rows": 2, "problems": [
        "line 2: start 'TBC' is not a date in the form YYYY-MM-DD",
        "line 2: finish 'tbd' is not a date in the form YYYY-MM-DD",
    ]}


def test_wbs_dependency_pattern_reads_whole_matches_and_falls_back_once(tmp_path):
    text = (
        "key,title,gate,owner,start,finish,status,depends_on\n"
        "X,Write examples,G1,A,,,DONE,5.003; 2.002; seed from 1.004 (for review); 5.003\n"
        "Y,Run examples,G1,A,,,DONE,1.004\n"
    )
    write(tmp_path, {"WBS.csv": text})
    mapping = wbs.guess_mapping(*wbs.read_rows(text))
    mapping["depends_on_pattern"] = r"\b(\d)\.(\d{3})\b"
    params = dict(source_id=1, commit="abc", project_id=1, snapshot_id=1, gate_keys={"G1"})
    result = wbs.extract(tmp_path, "WBS.csv", json.dumps(mapping), **params)
    assert [t["depends_on"] for t in result.rows["task_state"]] == ["5.003; 2.002; 1.004", "1.004"]
    assert not result.problems

    mapping["depends_on_pattern"] = "["
    result = wbs.extract(tmp_path, "WBS.csv", json.dumps(mapping), **params)
    assert [t["depends_on"] for t in result.rows["task_state"]] == [
        "5.003; 2.002; seed; from; 1.004; (for; review); 5.003", "1.004",
    ]
    assert [(p.line, p.reason) for p in result.problems] == [(None, "the depends_on_pattern is not a valid regular expression")]


def test_wbs_split_task_links_match_base_and_exact_parts():
    tasks = [
        {"key": "4.010/1", "gate_key": "G1", "status": "IN_PROGRESS"},
        {"key": "4.010/2", "gate_key": "G2", "status": "DONE"},
        {"key": "4.010/3", "gate_key": "G3", "status": "NOT_STARTED"},
    ]
    prs = [{"src_source_id": 2, "number": 19, "unit": "", "task_keys": "4.010"}]
    base = [{"kind": "TASK", "value": "4.010"}]
    part = [{"kind": "TASK", "value": "4.010/2"}]
    prefix = [{"kind": "TASK_PREFIX", "value": "4.010/2"}]
    assert evidence_subjects(base, tasks, prs) == {
        ("TASK", "4.010"), ("TASK", "4.010/1"), ("TASK", "4.010/2"), ("TASK", "4.010/3"), ("PR", "2#19"),
    }
    assert evidence_subjects(part, tasks, prs) == evidence_subjects(prefix, tasks, prs) == {
        ("TASK", "4.010"), ("TASK", "4.010/2"), ("PR", "2#19"),
    }
    params = dict(tasks=tasks, hand_tasks=[], prs=prs, unit_states=[], unit_stages=[])
    assert item_state(base, **params) == ("IN_PROGRESS", "1 of 3 linked done")
    assert item_state(part, **params) == ("CANDIDATE", "all 1 linked done")

    fact = {"subject_type": "task", "subject_key": "4.010", "kind": "blocker.stated"}
    subjects, facts_for_gate = judge.linked({"key": "G2"}, [], [fact], tasks, prs)
    assert subjects == {("GATE", "G2"), ("TASK", "4.010"), ("TASK", "4.010/2"), ("PR", "2#19")}
    assert facts_for_gate == [fact]


def test_github_adapter(tmp_path):
    folder = tmp_path / "gh"
    folder.mkdir()
    (folder / "pulls.json").write_text(json.dumps(saved_pulls()))
    (folder / "issues.json").write_text("[]")
    r = github.extract(folder, source_id=2, project_id=1, snapshot_id=1, branch_pattern="unit/<unit>; <unit>/<topic>", task_key_pattern=r"\b\d\.\d{3}\b")
    prs = {p["number"]: p for p in r.rows["pr_state"]}
    assert prs[12]["unit"] == "alpha" and prs[12]["task_keys"] == "1.001" and prs[12]["review_state"] == "PENDING"
    assert prs[12]["checks_state"] == "FAILING"
    assert prs[13]["unit"] == "beta" and prs[13]["review_state"] == "CHANGES_REQUESTED"
    assert prs[9]["state"] == "MERGED" and prs[9]["checks_state"] == "NONE"
    pending = [x for x in r.rows["review_state"] if x["state"] == "PENDING"]
    assert pending[0]["reviewer_raw"] == "bayu-dev" and pending[0]["requested_at"] == "2026-11-18T02:00:00Z"
    assert all(p["src_url"].startswith("https://github.com/") for p in r.rows["pr_state"])
