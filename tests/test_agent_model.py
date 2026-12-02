"""Agent settings, isolated editor command and credential matching with invented inputs."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pmd.cli import doctor_checks
from pmd.data import work
from pmd.model import codex_editor, editor
from pmd.web.app import create_app
from pmd.work.decide import credential_in_diff

from .conftest import NOW, ORIGIN, post


def test_agent_model_defaults_validation_and_provider_suggestion(config, conn, monkeypatch):
    config = replace(config, claude_model="claude-example", codex_model="codex-example")
    monkeypatch.setattr(codex_editor, "status", lambda _, provider: (f"{provider} fixture status", ""))
    app = create_app(config, now=lambda: NOW)
    assert work.agent_model(conn) == {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}
    with TestClient(app, base_url=ORIGIN) as client:
        html = client.get("/settings/agent").text
        assert 'value="codex" data-suggest-model="gpt-6.2-sol" checked' in html
        assert 'value="claude" data-suggest-model="claude-example"' in html
        assert '<option value="codex-example">' in html
        assert 'field.form.elements.agent_model.value = field.dataset.suggestModel;' in client.get("/static/pmd.js").text
        fields = {"agent_provider": "claude", "agent_model": "claude-example", "agent_effort": "xhigh"}
        for invalid in (dict(agent_provider="other"), dict(agent_effort="max"), dict(agent_model="bad model"),
                        dict(agent_model="a" * 65), dict(agent_model=" trailing")):
            assert "Agent model saved." not in post(client, "/settings/agent/model", {**fields, **invalid}).text
        assert work.agent_model(conn)["provider"] == "codex"
        html = post(client, "/settings/agent/model", fields).text
        assert "Agent model saved." in html and "claude fixture status" in html
        assert work.agent_model(conn) == {"provider": "claude", "model": "claude-example", "effort": "xhigh"}
        post(client, "/settings/agent/model", {**fields, "agent_model": ""})
        assert work.agent_model(conn)["model"] == ""


def test_agent_doctor_reports_status_and_isolation(config, conn, monkeypatch):
    monkeypatch.setattr(codex_editor.shutil, "which", lambda name: "/fake/codex" if name == "codex" else None)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        assert kwargs["timeout"] == 5
        return subprocess.CompletedProcess(args, 0, "Logged in", "")

    monkeypatch.setattr(codex_editor.subprocess, "run", run)
    lines = [message for _, message in doctor_checks(config)]
    assert "Agent model: codex · gpt-6.2-sol · high" in lines
    assert "Codex CLI installed · logged in" in lines
    assert codex_editor.ISOLATION_ERROR in lines
    assert calls == [["/fake/codex", "login", "status"]]


@pytest.mark.parametrize("read_only", (False, True))
def test_codex_editor_isolated_command_and_strict_report(config, tmp_path, monkeypatch, read_only):
    monkeypatch.setattr(codex_editor.shutil, "which", lambda name: "/fake/" + name)
    monkeypatch.setenv("OPENAI_API_KEY", "example-placeholder")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home directory"))

    def run(args, **kwargs):
        assert args[:5] == ["/fake/systemd-run", "--user", "--pipe", "--wait", "--collect"]
        assert f"--working-directory={tmp_path}" in args and "RuntimeMaxSec=20s" in args
        blocked = next(arg for arg in args if arg.startswith("InaccessiblePaths="))
        assert all(str(config.data_dir / name) in blocked for name in ("secrets", "pmd.sqlite3", "pmd.sqlite3-wal", "pmd.sqlite3-shm"))
        assert all(str(tmp_path / "home directory" / name) in blocked for name in
                   (".ssh", ".claude", ".config/gh", ".git-credentials"))
        assert args[args.index("/usr/bin/env") + 1] == "-i"
        assert "OPENAI_API_KEY" not in kwargs["env"]
        assert not any("example-placeholder" in arg for arg in args)
        assert f"CODEX_HOME={tmp_path / 'codex home'}" in args
        assert kwargs["cwd"] == tmp_path and kwargs["timeout"] == 20
        assert ".pmd-input/action.json" in kwargs["input"]
        assert json.loads((tmp_path / ".pmd-input/action.json").read_text()) == {"text": "example"}
        assert args[args.index("--sandbox") + 1] == ("read-only" if read_only else "workspace-write")
        assert args[args.index("--model") + 1] == "gpt-6.2-sol"
        assert 'model_reasoning_effort="high"' in args
        assert {"--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--ephemeral",
                'web_search="disabled"', "project_doc_max_bytes=0", "sandbox_workspace_write.network_access=false",
                "apps", "hooks", "multi_agent", "multi_agent_v2", "skill_search"} <= set(args)
        assert "shell_tool" not in args and "unified_exec" not in args and args[-1] == "-"
        schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
        assert set(schema["required"]) == set(schema["properties"])
        assert schema["$defs"]["InputReport"]["required"] == ["event", "how", "reply", "draft_answer", "doubt"]
        assert "default" not in json.dumps(schema)
        output = Path(args[args.index("--output-last-message") + 1])
        output.write_text(json.dumps(dict(outcome="NO_CHANGE", summary="Example answer", inputs=[], conflicts=[],
                                          doubts=[], plan=None)))
        return subprocess.CompletedProcess(args, 0, "", codex_editor.STARTED + "\n")

    monkeypatch.setattr(codex_editor.subprocess, "run", run)
    result = editor.call("Review the example", {"text": "example"}, config=config, cwd=tmp_path, timeout=20,
                         budget_usd=0, read_only=read_only)
    assert result.provider == "codex" and result.cost == 0 and editor.parse(result.data)


@pytest.mark.parametrize(("has_systemd", "status", "stderr", "match", "limited"), [
    (False, 0, "", "systemd-run isolation", False),
    (True, 1, "permission denied in the namespace", "systemd-run isolation", False),
    (True, 1, codex_editor.STARTED + "\nYou've hit your usage limit", "Codex usage limit", True),
    (True, 1, codex_editor.STARTED + "\nNot logged in", "Run codex login", False),
])
def test_codex_editor_outcomes(config, tmp_path, monkeypatch, has_systemd, status, stderr, match, limited):
    monkeypatch.setattr(codex_editor.shutil, "which", lambda name: "/fake/" + name if has_systemd or name == "codex" else None)
    calls = []

    def run(args, **kwargs):
        calls.append(args[0])
        return subprocess.CompletedProcess(args, status, "", stderr)

    monkeypatch.setattr(codex_editor.subprocess, "run", run)
    result = editor.call("Review example", {}, config=config, cwd=tmp_path, timeout=5, budget_usd=0)
    assert match in result.error and result.limited == limited
    assert calls == (["/fake/systemd-run"] if has_systemd else [])


@pytest.mark.parametrize("value", [
    *(prefix + b"x" * 32 for prefix in (b"ghp_", b"gho_", b"ghu_", b"ghs_", b"ghr_", b"github_pat_")),
    *(prefix + b"x" * 32 for prefix in (b"sk-", b"sk-proj-", b"sk-ant-")),
    *(b'"' + key + b'": "' + b"x" * 25 + b'"' for key in (b"access_token", b"refresh_token", b"id_token")),
    b"eyJ" + b"x" * 20 + b"." + b"x" * 20 + b"." + b"x" * 20,
    b"-----BEGIN OPENSSH PRIVATE KEY-----",
])
def test_scan_matches_additions_and_returns_only_location(value):
    patch = b'diff --git a/example b/example\n--- a/example\n+++ "b/example\\040file"\n@@ -3,2 +9,2 @@\n context\n-old\n+' + value
    assert credential_in_diff(patch) == ("example file", 10)


def test_scan_ignores_context_deletions_and_short_examples():
    value = b"ghp_" + b"x" * 32
    patch = b"diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1,2 +1,2 @@\n " + value
    assert not credential_in_diff(patch + b"\n-" + value + b'\n+ghp_abc "id_token": "short"\n')
