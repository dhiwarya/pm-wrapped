"""``pm-dash doctor`` (Part 1 §5-1, Part 3 §12-1)."""

import sqlite3
from contextlib import closing

from pmd.cli import doctor_checks, inside_git_work_tree, main
from pmd.config import Config, load
from pmd.data import db, hand, work


def test_doctor_passes_for_a_clean_data_dir(tmp_path):
    results = doctor_checks(Config(data_dir=tmp_path / "data"))
    assert all(ok for ok, _ in results), results


def test_doctor_refuses_data_dir_inside_a_git_work_tree(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    data = tmp_path / "repo" / "data"
    assert inside_git_work_tree(data) == (tmp_path / "repo").resolve()
    results = dict((text.split(" (")[0], ok) for ok, text in doctor_checks(Config(data_dir=data)))
    assert results[f"data directory {data} is outside any git work tree"] is False


def test_doctor_refuses_a_public_listen_address(tmp_path):
    results = doctor_checks(Config(data_dir=tmp_path / "d", listen_host="0.0.0.0"))
    assert any(not ok and "loopback" in text for ok, text in results)


def test_doctor_flags_loose_secret_files(tmp_path):
    secrets = tmp_path / "d" / "secrets"
    secrets.mkdir(parents=True, mode=0o700)
    token = secrets / "github-token"
    token.write_text("x")
    token.chmod(0o644)
    results = doctor_checks(Config(data_dir=tmp_path / "d"))
    assert any(not ok and "github-token" in text for ok, text in results)


def test_load_config(tmp_path):
    f = tmp_path / "config.toml"
    f.write_text('data_dir = "/tmp/pmd-test"\ntailnet_name = "Laptop.tail1.ts.net"\nport = 9000\n')
    cfg = load(f)
    assert cfg.port == 9000 and "laptop.tail1.ts.net" in cfg.allowed_hosts
    assert load(tmp_path / "missing.toml") == Config()


def test_agent_once_polls_and_exits(tmp_path):
    data = tmp_path / "data"
    config = tmp_path / "config.toml"
    config.write_text(f'data_dir = "{data}"\n')
    assert main(["--config", str(config), "agent", "--once"]) == 0
    conn = db.connect(Config(data_dir=data).db_path)
    try:
        assert work.setting(conn, "agent_service_polled_at")
        assert work.setting(conn, "agent_service_seen_at") is None
    finally:
        conn.close()


def test_web_starts_when_only_the_agent_git_identity_is_missing(monkeypatch, capsys, tmp_path):
    """A missing git identity stops the agent's commits, not the dashboard."""
    import sys
    import types

    from pmd import cli as cli_module

    started = []
    monkeypatch.setattr(cli_module, "doctor_checks", lambda config: [(True, "fine"), (False, cli_module.GIT_IDENTITY)])
    monkeypatch.setitem(sys.modules, "uvicorn", types.SimpleNamespace(run=lambda *a, **k: started.append(True)))
    monkeypatch.setattr("pmd.web.app.create_app", lambda *a, **k: object())
    config = types.SimpleNamespace(listen_host="127.0.0.1", port=0)
    assert cli_module.cmd_web(config) == 0
    assert started and "WARN  " + cli_module.GIT_IDENTITY in capsys.readouterr().err

    monkeypatch.setattr(cli_module, "doctor_checks", lambda config: [(False, "database failed to open")])
    assert cli_module.cmd_web(config) == 1


def test_backup_compacts_free_pages_and_restores_both_copy_formats(tmp_path, config, conn):
    hand.create_project(conn, "DEMO", "Invented project")
    conn.execute("CREATE TABLE old_payload (data BLOB)")
    conn.execute("INSERT INTO old_payload VALUES (zeroblob(2097152))")
    conn.execute("DROP TABLE old_payload")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    assert conn.execute("PRAGMA freelist_count").fetchone()[0] > 100
    original_size = config.db_path.stat().st_size

    legacy = tmp_path / "legacy.sqlite3"
    with closing(sqlite3.connect(legacy)) as old_backup:
        conn.backup(old_backup)
    assert legacy.stat().st_size == original_size

    settings = tmp_path / "backup.toml"
    settings.write_text(f'data_dir = "{config.data_dir}"\n')
    assert main(["--config", str(settings), "backup"]) == 0
    compact, = (config.data_dir / "backup").glob("pmd-*.sqlite3")
    assert compact.stat().st_size < original_size / 2
    with closing(sqlite3.connect(compact)) as copy:
        assert copy.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert copy.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert copy.execute("PRAGMA foreign_key_check").fetchall() == []

    for source in (compact, legacy):
        restored = Config(data_dir=tmp_path / source.stem)
        settings.write_text(f'data_dir = "{restored.data_dir}"\n')
        assert main(["--config", str(settings), "restore", str(source)]) == 0
        with closing(db.connect(restored.db_path)) as store:
            assert store.execute("SELECT name FROM project").fetchone()[0] == "Invented project"
