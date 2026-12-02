"""The Codex editor and its systemd isolation boundary."""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import cli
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


def call(prompt, schema, *, config, cwd, timeout, model, effort, read_only):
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
                                sandbox="read-only" if read_only else "workspace-write")
        try:
            done = subprocess.run(_service(service, config, cwd, timeout, command, env), cwd=cwd, env=systemd_environment(env),
                                  input=prompt, capture_output=True, text=True, errors="replace", timeout=timeout)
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
