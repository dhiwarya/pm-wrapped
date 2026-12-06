"""Calls the Claude Code CLI headless, with read tools only (Part 3 §10-5, §11-4).

``--restricted`` removes every tool that runs commands or code and WebFetch,
ignores user, project and local settings files, and confines the file tools to the
working directory. ``--tools`` then names the whole tool set. Checked against
Claude Code 2.1.321 on 2026-11-25.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import stream


@dataclass
class CliResult:
    data: dict | None
    cost: float = 0.0
    seconds: float = 0.0
    error: str = ""
    limited: bool = False
    provider: str = "claude"


LIMIT = re.compile(
    r"(?:you(?:'|’| ha)ve hit (?:your|the) (?:usage |session |weekly |daily )?limit|"
    r"usage[_ ]limit|rate[_ -]limit|quota exceeded|exceeded (?:your |the )?(?:quota|budget)|"
    r"budget (?:limit |has been )?(?:reached|exceeded)|error_max_budget_usd|\b429\b)",
    re.IGNORECASE,
)


def build_command(prompt: str, schema: dict, *, tools: str, model: str | None, budget_usd: float,
                  effort: str | None = None, binary: str = "claude") -> list[str]:
    cmd = [
        binary, "-p", prompt,
        "--restricted",
        "--tools", tools,
        "--strict-mcp-config",
        "--no-session-persistence",
        "--output-format", "stream-json", "--verbose",
        "--json-schema", json.dumps(schema, separators=(",", ":")),
        "--max-budget-usd", f"{budget_usd:.2f}",
    ]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    return cmd


def _env(token_file: Path | None) -> dict[str, str]:
    # Hand the CLI nothing but what it needs: no GitHub token, no PMD settings.
    keep = ("HOME", "PATH", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL", "TERM")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"):
        if k in os.environ:
            env[k] = os.environ[k]
    if token_file is not None and token_file.exists():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token_file.read_text(encoding="utf-8").strip()
    return env


class ClaudeEvents:
    def __init__(self, emit):
        self.emit = emit
        self.result = None
        self.limited = False
        self.commands = {}

    def line(self, line):
        event = stream.object_line(line)
        kind = event.get("type")
        if kind == "result":
            self.result = event
        elif not self.limited and (kind == "error" or not event):
            self.limited = bool(LIMIT.search(line))
        message = event.get("message")
        if self.emit and kind == "error":
            error = event.get("error")
            text = error.get("message") if isinstance(error, dict) else message
            if isinstance(text, str) and text:
                self.emit("ERROR", text)
        if not self.emit or not isinstance(message, dict):
            return
        for block in stream.objects(message.get("content")):
            if kind == "assistant":
                self.assistant(block)
            elif kind == "user" and block.get("type") == "tool_result":
                self.tool_result(block)

    def assistant(self, block):
        kind = block.get("type")
        if kind in ("thinking", "text"):
            if isinstance(block.get(kind), str) and block[kind]:
                self.emit("REASONING" if kind == "thinking" else "MESSAGE", block[kind])
        elif kind == "tool_use" and isinstance(block.get("input"), dict):
            name, args = block.get("name"), block["input"]
            if name in ("Edit", "Write", "MultiEdit"):
                if isinstance(args.get("file_path"), str) and args["file_path"]:
                    self.emit("FILE", args["file_path"])
            elif name in ("Read", "Glob", "Grep", "Bash"):
                if name == "Bash":
                    command = args.get("command")
                else:
                    fields = ("file_path",) if name == "Read" else ("pattern", "path")
                    command = " ".join([name, *(args[key] for key in fields if isinstance(args.get(key), str))])
                if isinstance(command, str) and command:
                    self.emit("COMMAND", command)
                    if isinstance(block.get("id"), str):
                        self.commands[block["id"]] = (command, name == "Bash")

    def tool_result(self, block):
        ref = block.get("tool_use_id")
        if not isinstance(ref, str) or ref not in self.commands:
            return
        command, bash = self.commands.pop(ref)
        failed = block.get("is_error") is True
        if bash or failed:
            content = block.get("content", "")
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in stream.objects(content)
                                    if isinstance(part.get("text"), str))
            self.emit("COMMAND", stream.command_text(command, exit_code=block.get("exit_code"),
                                                     output=content if bash else "",
                                                     status="Failed" if failed else "Finished"))


def call(prompt: str, schema: dict, *, cwd: Path, tools: str = "Read,Glob,Grep", model: str | None = None,
         effort: str | None = None, budget_usd: float = 1.0, timeout: int = 600, token_file: Path | None = None,
         binary: str = "claude", on_event=None) -> CliResult:
    if shutil.which(binary) is None:
        return CliResult(None, error=f"{binary} is not installed or not on PATH")
    started = time.monotonic()
    events = ClaudeEvents(on_event)
    try:
        command = build_command(prompt, schema, tools=tools, model=model, effort=effort,
                                budget_usd=budget_usd, binary=binary)
        done = stream.run(command, cwd=cwd, timeout=timeout, env=_env(token_file), on_line=events.line)
    except subprocess.TimeoutExpired:
        return CliResult(None, seconds=time.monotonic() - started, error=f"the model call timed out after {timeout} s")
    except OSError:
        return CliResult(None, error="could not start the Claude CLI")
    seconds = time.monotonic() - started
    envelope = events.result
    if envelope is None:
        limited = bool(LIMIT.search(done.stderr) or events.limited)
        return CliResult(None, seconds=seconds, error="Claude usage limit reached" if limited else
                         f"the Claude CLI gave no JSON (exit {done.returncode})", limited=limited)
    try:
        cost = float(envelope.get("total_cost_usd") or 0)
    except (ValueError, TypeError):
        cost = 0.0
    if done.returncode or envelope.get("is_error") or envelope.get("subtype") != "success" or not envelope.get("structured_output"):
        details = " ".join(str(envelope.get(k, "")) for k in ("subtype", "result", "errors", "error", "stop_reason"))
        limited = bool(LIMIT.search(details) or LIMIT.search(done.stderr))
        if limited or done.returncode or envelope.get("is_error") or envelope.get("subtype") != "success":
            return CliResult(None, cost=cost, seconds=seconds,
                             error="Claude usage limit reached" if limited else "the Claude model call failed", limited=limited)
    data = envelope.get("structured_output")
    if not isinstance(data, dict):
        return CliResult(None, cost=cost, seconds=seconds, error="the answer did not match the output form")
    return CliResult(data, cost=cost, seconds=seconds)
