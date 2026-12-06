"""Command-line entry points for the dashboard and its data."""

from __future__ import annotations

import argparse
import sqlite3
import stat
import sys
from pathlib import Path

from . import __version__
from .config import LOOPBACK, Config, load


def inside_git_work_tree(path: Path) -> Path | None:
    """The first parent holding a ``.git`` entry, if any (L-1, Part 1 §5-1)."""
    for parent in [path.resolve(), *path.resolve().parents]:
        if (parent / ".git").exists():
            return parent
    return None


def doctor_checks(config: Config) -> list[tuple[bool, str]]:
    results: list[tuple[bool, str]] = []
    repo = inside_git_work_tree(config.data_dir)
    results.append(
        (repo is None, f"data directory {config.data_dir} is outside any git work tree"
         + ("" if repo is None else f" (it is inside {repo})"))
    )
    results.append(
        (config.listen_host in LOOPBACK, f"listen address {config.listen_host} is loopback only (Part 3 §11-6)")
    )
    secrets = config.data_dir / "secrets"
    if secrets.exists():
        loose = [p.name for p in [secrets, *secrets.iterdir()] if stat.S_IMODE(p.stat().st_mode) & 0o077]
        results.append((not loose, "secrets are readable by their owner only" + (f" (fix: {', '.join(loose)})" if loose else "")))
    import shutil
    import subprocess

    claude = shutil.which("claude")
    if claude:
        try:
            out = subprocess.run([claude, "--help"], capture_output=True, text=True, timeout=30).stdout
            missing = [o for o in ("--restricted", "--tools", "--json-schema", "--strict-mcp-config", "--no-session-persistence", "--max-budget-usd") if o not in out]
            results.append((not missing, "Claude Code CLI has the options the model step needs" + (f" (missing: {', '.join(missing)})" if missing else "")))
        except (OSError, subprocess.TimeoutExpired) as exc:
            results.append((False, f"Claude Code CLI did not answer: {exc}"))
    else:
        results.append((True, "Claude Code CLI not found: onboarding and prose reading will be skipped, the rest works"))
    if config.codex_fallback:
        codex = shutil.which("codex")
        results.append((True, "Codex CLI available for fallback" if codex else "Codex fallback unavailable: Codex CLI is not on PATH"))
    token = config.data_dir / "secrets" / "github-token"
    results.append((True, "GitHub token present" if token.exists() else "no GitHub token: PRs, reviews and issues will not be read"))
    write_token = secrets / "github-write-token"
    results.append((True, "GitHub write token present" if write_token.is_file()
                    else "no GitHub write token: the work agent is OFF"))
    if write_token.exists():
        results.append((write_token.is_file() and stat.S_IMODE(write_token.stat().st_mode) == 0o600,
                        "GitHub write token must be a file with mode 600"))
    results.append((True, "systemd-run available" if shutil.which("systemd-run")
                    else "systemd-run unavailable: check commands will run without network isolation"))
    try:
        from .data import db, work
        from .model import codex_editor

        conn = db.open_store(config.db_path)
        version = conn.execute("SELECT max(version) FROM schema_version").fetchone()[0]
        enabled = conn.execute("SELECT 1 FROM source_agent WHERE mode IN ('ASK', 'AUTO') LIMIT 1").fetchone()
        model = work.agent_model(conn)
        conn.close()
        cli_status, isolation_error = codex_editor.status(config, model["provider"])
        results.append((True, f"Agent model: {model['provider']} · {model['model'] or 'CLI default'} · {model['effort']}"))
        results.append((True, cli_status))
        if isolation_error:
            # The web service uses doctor checks too, and Settings can switch the provider.
            results.append((True, isolation_error))
        if enabled:
            results.append((bool(config.git_name.strip() and config.git_email.strip()), GIT_IDENTITY))
        results.append((True, f"database {config.db_path} opens, schema version {version}"))
    except Exception as exc:  # noqa: BLE001 - report any failure
        results.append((False, f"database {config.db_path} failed to open: {exc}"))
    return results


def cmd_doctor(config: Config) -> int:
    results = doctor_checks(config)
    for ok, text in results:
        print(("ok    " if ok else "FAIL  ") + text)
    return 0 if all(ok for ok, _ in results) else 1


GIT_IDENTITY = "git_name and git_email are required for the work agent"
WEB_WARNINGS = {GIT_IDENTITY}


def cmd_web(config: Config, config_path: Path | None = None) -> int:
    checks = doctor_checks(config)
    # The agent refuses to commit without a git identity; the dashboard itself still works.
    for ok, text in checks:
        if not ok and text in WEB_WARNINGS:
            print("WARN  " + text, file=sys.stderr)
    failed = [text for ok, text in checks if not ok and text not in WEB_WARNINGS]
    if failed:
        for text in failed:
            print("FAIL  " + text, file=sys.stderr)
        print("pm-dash web refuses to start. Run `pm-dash doctor` for details.", file=sys.stderr)
        return 1
    import uvicorn

    from .web.app import create_app

    uvicorn.run(create_app(config, config_path=config_path), host=config.listen_host, port=config.port, proxy_headers=False, log_level="info")
    return 0


def cmd_run(config: Config, args) -> int:
    from .run.controller import feed, refresh, run, tick

    if args.command == "tick":
        outcomes = tick(config, trigger=args.trigger)
    elif args.command == "refresh":
        outcomes = refresh(config, project_key=args.project)
    elif args.command == "feed":
        outcomes = [(args.name, feed(config, args.name, trigger=args.trigger, project_key=args.project))]
    else:
        outcomes = [("baseline", run(config, trigger=getattr(args, "trigger", "hand"),
                                    project_key=args.project, source_key=getattr(args, "source", None)))]
    exit_code = 0
    for name, outcome in outcomes:
        prefix = f"{name} " if name else ""
        details = " ".join("; ".join(filter(None, (outcome.message, *outcome.problems))).splitlines())
        print(f"{prefix}{outcome.result}: run {outcome.run_id or '-'} {details}".rstrip())
        if outcome.result not in ("OK", "PARTIAL", "SKIPPED"):
            exit_code = 1
    return exit_code


def cmd_onboard(config: Config, args) -> int:
    from .onboard.agent import onboard

    outcome = onboard(config, args.project)
    print(f"{outcome.result}: onboarding {outcome.onboarding_id or '-'}, {outcome.proposals} proposals, "
          f"{outcome.dropped} dropped by the quote check. {outcome.message}".rstrip())
    return 0 if outcome.result == "OK" else 1


def cmd_copy(config: Config, args) -> int:
    from .data import backup
    from .run.lock import Busy, exclusive

    target = config.db_path if args.command == "restore" else config.data_dir / "backup"
    if inside_git_work_tree(target):
        print("Choose a data directory outside any Git working tree.", file=sys.stderr)
        return 1
    try:
        if args.command == "restore":
            path = backup.restore(args.backup, config.db_path)
        else:
            with exclusive(config.data_dir / "backup.lock", "backup"):
                path = backup.create(config.db_path)
    except (OSError, sqlite3.Error, ValueError, Busy) as exc:
        print(f"Could not {args.command}: {exc}", file=sys.stderr)
        return 1
    print(f"{'Restored' if args.command == 'restore' else 'Backed up'} {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pm-dash", description="Project Manager Dashboard")
    parser.add_argument("--version", action="version", version=f"pm-dash {__version__}")
    parser.add_argument("--config", type=Path, help="installation settings file (default: $PMD_CONFIG or ~/.config/pm-dash/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("web", help="serve the dashboard on the loopback address")
    sub.add_parser("doctor", help="check the installation")
    p_agent = sub.add_parser("agent", help="poll GitHub and work the PR queue")
    p_agent.add_argument("--once", action="store_true", help="poll once and take at most one action")
    from .rules.schedule import FEEDS

    p_base = sub.add_parser("baseline", help="read all inputs for one project")
    p_base.add_argument("--project", required=True)
    p_base.add_argument("--source", help="one enabled source key")
    p_feed = sub.add_parser("feed", help="refresh one feed")
    p_feed.add_argument("name", choices=FEEDS)
    p_feed.add_argument("--project", help="one project key (default: all active projects)")
    p_refresh = sub.add_parser("refresh", help="read documents, pulls, issues and gate health")
    p_refresh.add_argument("--project", help="one project key (default: all active projects)")
    p_tick = sub.add_parser("tick", help="run each due feed when scheduled reads are on",
                            description="Scheduled ticks do nothing unless scheduled reads are on.")
    for command in (p_feed, p_tick):
        command.add_argument("--trigger", choices=["schedule", "hand"], required=True)
    p_run = sub.add_parser("run", help="read a baseline for all active projects")
    p_run.add_argument("--trigger", choices=["schedule", "hand"], default="hand")
    p_run.add_argument("--project", help="one project key (default: all active projects)")
    p_run.add_argument("--baseline", action="store_true", help=argparse.SUPPRESS)
    p_onb = sub.add_parser("onboard", help="read a project's sources and propose its setup")
    p_onb.add_argument("--project", required=True)
    sub.add_parser("backup", help="make a consistent copy of the dashboard database")
    p_restore = sub.add_parser("restore", help="restore a backup into an empty data directory")
    p_restore.add_argument("backup", type=Path)
    args = parser.parse_args(argv)
    config = load(args.config)
    if args.command in ("baseline", "feed", "refresh", "tick", "run"):
        return cmd_run(config, args)
    if args.command == "agent":
        from .work.service import run_service

        return run_service(config, once=args.once)
    if args.command == "onboard":
        return cmd_onboard(config, args)
    if args.command in ("backup", "restore"):
        return cmd_copy(config, args)
    if args.command == "web":
        import os

        return cmd_web(config, args.config or (Path(os.environ["PMD_CONFIG"]) if os.environ.get("PMD_CONFIG") else None))
    return cmd_doctor(config)


if __name__ == "__main__":
    raise SystemExit(main())
