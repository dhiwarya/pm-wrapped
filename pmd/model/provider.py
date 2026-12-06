"""Model routing. Codex receives input inline with its tool surfaces disabled."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from ..config import Config
from . import cli


def _strict(schema: dict) -> dict:
    """Adapt the shared schema to Codex's strict structured output format."""
    schema = {key: value for key, value in schema.items() if key != "default"}
    if "$defs" in schema:
        schema["$defs"] = {key: _strict(value) for key, value in schema["$defs"].items()}
    if "anyOf" in schema:
        schema["anyOf"] = [_strict(value) for value in schema["anyOf"]]
    if schema.get("type") == "object" and "properties" in schema:
        required = set(schema.get("required", ()))
        properties = {key: _strict(value) for key, value in schema["properties"].items()}
        for key in properties.keys() - required:
            alternatives = properties[key].get("anyOf", [properties[key]])
            if {"type": "null"} not in alternatives:
                properties[key] = {"anyOf": [*alternatives, {"type": "null"}]}
        schema.update(properties=properties, required=list(properties), additionalProperties=False)
    if schema.get("type") == "array":
        schema["items"] = _strict(schema["items"])
    return schema


def _omit_nulls(value):
    if isinstance(value, dict):
        return {key: _omit_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_omit_nulls(item) for item in value]
    return value


def codex_command(binary, schema_path, output, *, model, effort, sandbox, shell_tools, stream_events=False):
    args = [binary, "-a", "never", "exec", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "--ephemeral", "--sandbox", sandbox, "-c", 'web_search="disabled"',
            "-c", "sandbox_workspace_write.network_access=false", "-c", "project_doc_max_bytes=0"]
    if not shell_tools:
        args += ["--disable", "shell_tool", "--disable", "unified_exec"]
    for feature in ("apps", "hooks", "multi_agent", "multi_agent_v2", "skill_search"):
        args += ["--disable", feature]
    if model:
        args += ["--model", model]
    if effort:
        args += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
    if stream_events:
        args += ["--json", "-c", 'model_reasoning_summary="auto"']
    return args + ["--output-schema", str(schema_path), "--output-last-message", str(output), "-"]


def codex(prompt: str, schema: dict, *, timeout: int, model: str | None = None, effort: str | None = None) -> cli.CliResult:
    started = time.monotonic()
    data = None
    error = ""
    binary = shutil.which("codex")
    if binary is None:
        return cli.CliResult(None, error="the Codex CLI is not on PATH", provider="codex")
    with tempfile.TemporaryDirectory(prefix="pmd-codex-") as dirname:
        root = Path(dirname)
        schema_path = root / "schema.json"
        output = root / "answer.json"
        schema_path.write_text(json.dumps(_strict(schema)), encoding="utf-8")
        args = codex_command(binary, schema_path, output, model=model, effort=effort,
                             sandbox="read-only", shell_tools=False)
        keep = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL", "CODEX_HOME", "OPENAI_API_KEY")
        env = {name: os.environ[name] for name in keep if name in os.environ}
        try:
            done = subprocess.run(args, input=prompt, text=True, capture_output=True, cwd=root, env=env, timeout=timeout)
            if done.returncode:
                error = f"the Codex CLI exited with status {done.returncode}"
            else:
                answer = json.loads(output.read_text(encoding="utf-8"))
                if isinstance(answer, dict):
                    data = _omit_nulls(answer)
                else:
                    error = "the Codex CLI returned an invalid answer"
        except subprocess.TimeoutExpired:
            error = f"the Codex CLI timed out after {timeout} s"
        except (OSError, ValueError):
            error = "could not read a structured answer from the Codex CLI"
    return cli.CliResult(data, seconds=time.monotonic() - started, error=error, provider="codex")


def call(prompt: str, schema: dict, *, config: Config, cwd: Path, timeout: int, budget_usd: float,
         model: str | None = None, tools: str = "", fallback_prompt: Callable[[], str] | None = None) -> cli.CliResult:
    result = cli.call(prompt, schema, cwd=cwd, tools=tools, timeout=timeout, budget_usd=budget_usd,
                      model=config.claude_model or model, effort=config.claude_effort,
                      token_file=config.data_dir / "secrets" / "claude-token")
    remaining = int(timeout - result.seconds)
    if not (result.limited and config.codex_fallback and remaining > 0):
        return result
    fallback = codex(fallback_prompt() if fallback_prompt else prompt, schema,
                     timeout=remaining, model=config.codex_model, effort=config.codex_effort)
    return replace(fallback, seconds=result.seconds + fallback.seconds, cost=result.cost)
