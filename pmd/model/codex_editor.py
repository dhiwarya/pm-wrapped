"""The Codex editor and its systemd isolation boundary."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from . import cli, stream
from .provider import _omit_nulls, _strict, codex_command

ISOLATION_ERROR = "Codex editor needs systemd-run isolation on this host. Choose Claude or install systemd."
STARTED = "PMD_CODEX_EDITOR_STARTED"
LOGIN_ERROR = re.compile(r"not logged in|unauthorized|authentication|\b401\b|codex login", re.I)


def _environment():
    keep = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "CODEX_HOME")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.setdefault("HOME", str(Path.home()))
    env.setdefault("PATH", os.defpath)
    return env


def _service(binary, config, cwd, timeout, command, env):
    home = Path(env["HOME"])
    data = config.data_dir.resolve()
    db = data / "pmd.sqlite3"
    hidden = [str(data / "secrets")]
    hidden += [f"-{path}" for path in (db, f"{db}-wal", f"{db}-shm", home / ".ssh", home / ".claude",
                                       home / ".config/gh", home / ".git-credentials")]
    paths = " ".join(json.dumps(path, ensure_ascii=False) for path in hidden)
    return [binary, "--user", "--pipe", "--wait", "--collect", f"--working-directory={cwd}",
            "-p", f"RuntimeMaxSec={timeout}s", "-p", f"InaccessiblePaths={paths}",
            "/usr/bin/env", "-i", *(f"{key}={value}" for key, value in env.items()),
            "/bin/sh", "-c", f'printf "{STARTED}\\n" >&2; exec "$@"', "codex-editor", *command]


def systemd_environment(env):
    """``systemd-run --user`` needs the user manager's bus; the unit itself still gets ``env -i``."""
    return {**env, **{key: os.environ[key] for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
                      if key in os.environ}}


def _started(stderr):
    return STARTED in stderr.splitlines()


def isolation_available(config):
    binary = shutil.which("systemd-run")
    if not binary:
        return False
    env = _environment()
    try:
        done = subprocess.run(_service(binary, config, config.data_dir.resolve(), 5, ["/bin/true"], env),
                              env=systemd_environment(env), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0 and _started(done.stderr)


def _event(line, emit):
    event = stream.object_line(line)
    event_type = event.get("type")
    if event_type in ("turn.failed", "error"):
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else event.get("message")
        if isinstance(message, str) and message:
            emit("ERROR", message)
        return
    item = event.get("item")
    if event_type not in ("item.started", "item.completed") or not isinstance(item, dict):
        return
    kind = item.get("type")
    if kind == "command_execution" and isinstance(item.get("command"), str):
        emit("COMMAND", stream.command_text(item["command"], exit_code=item.get("exit_code"),
                                           output=item.get("aggregated_output"),
                                           status="Running" if event_type == "item.started" else "Finished"))
    elif event_type == "item.completed":
        if kind == "file_change":
            paths = [change["path"] for change in stream.objects(item.get("changes"))
                     if isinstance(change.get("path"), str) and change["path"]]
            if paths:
                emit("FILE", "\n".join(paths))
        elif kind in ("reasoning", "agent_message", "error"):
            text = item.get("message" if kind == "error" else "text")
            if isinstance(text, str) and text:
                emit({"reasoning": "REASONING", "agent_message": "MESSAGE", "error": "ERROR"}[kind], text)


def _kill_unit(unit, env):
    systemctl = shutil.which("systemctl")
    if systemctl:
        try:
            subprocess.run([systemctl, "--user", "kill", "--signal=SIGKILL", unit],
                           env=env, capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass  # The unit also has its own RuntimeMaxSec deadline.


def call(prompt, schema, *, config, cwd, timeout, model, effort, read_only, on_event=None):
    service = shutil.which("systemd-run")
    if not service:
        return cli.CliResult(None, error=ISOLATION_ERROR, provider="codex")
    binary = shutil.which("codex")
    if not binary:
        return cli.CliResult(None, error="The Codex CLI is not on PATH.", provider="codex")
    env = _environment()
    started = time.monotonic()
    data, error, limited = None, "", False
    done = None
    with tempfile.TemporaryDirectory(prefix="pmd-codex-editor-") as dirname:
        schema_path = Path(dirname) / "schema.json"
        output = Path(dirname) / "answer.json"
        schema_path.write_text(json.dumps(_strict(schema)), encoding="utf-8")
        command = codex_command(binary, schema_path, output, model=model, effort=effort, shell_tools=True,
                                sandbox="read-only" if read_only else "workspace-write", stream_events=True)
        unit = f"pmd-codex-editor-{uuid4().hex}.service"
        args = _service(service, config, cwd, timeout, command, env)
        args.insert(5, f"--unit={unit}")  # among systemd-run options, before --working-directory
        service_env = systemd_environment(env)
        try:
            done = stream.run(args, cwd=cwd, env=service_env, input=prompt, timeout=timeout,
                              on_line=lambda line: _event(line, on_event) if on_event else None)
            if not _started(done.stderr):
                error = ISOLATION_ERROR
            elif done.returncode:
                limited = bool(cli.LIMIT.search(done.stderr))
                if limited:
                    error = "Codex usage limit reached"
                elif LOGIN_ERROR.search(done.stderr):
                    error = "Codex authentication failed. Run codex login."
                else:
                    error = f"The Codex CLI exited with status {done.returncode}."
            else:
                answer = json.loads(output.read_text(encoding="utf-8"))
                if isinstance(answer, dict):
                    data = _omit_nulls(answer)
                else:
                    error = "The Codex CLI returned an invalid structured answer."
        except subprocess.TimeoutExpired as exc:
            _kill_unit(unit, service_env)
            stderr = exc.stderr or b""
            if isinstance(stderr, bytes):
                stderr = stderr.decode(errors="replace")
            error = f"The Codex CLI timed out after {timeout} s." if _started(stderr) else ISOLATION_ERROR
        except OSError:
            error = "Could not read a structured answer from the Codex CLI." if done is not None else ISOLATION_ERROR
        except ValueError:
            error = "The Codex CLI returned an invalid structured answer."
    return cli.CliResult(data, seconds=time.monotonic() - started, error=error, limited=limited, provider="codex")


def status(config, provider):
    binary = shutil.which(provider)
    label = "Codex" if provider == "codex" else "Claude"
    isolation = provider == "claude" or isolation_available(config)
    message = f"{label} CLI is not on PATH."
    if binary:
        args = ["login", "status"] if provider == "codex" else ["--version"]
        try:
            done = subprocess.run([binary, *args], capture_output=True, text=True, timeout=5,
                                  env=_environment() if provider == "codex" else None)
            if provider == "codex":
                message = "Codex CLI installed · " + ("logged in" if done.returncode == 0 else "login required")
            elif done.returncode == 0:
                claude_home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
                configured = (
                    (config.data_dir / "secrets" / "claude-token").is_file()
                    or (claude_home / ".credentials.json").is_file()
                    or any(os.environ.get(key) for key in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"))
                )
                message = "Claude CLI installed · " + ("credentials configured" if configured else "login unverified")
            else:
                message = "Claude CLI did not return a version."
        except (OSError, subprocess.TimeoutExpired):
            message = f"{label} CLI did not answer."
    return message, "" if isolation else ISOLATION_ERROR
