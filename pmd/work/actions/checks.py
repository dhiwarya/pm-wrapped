"""Inputs for fixing CI and the WK-5 source check command."""

import os
import re
import shutil
import signal
import subprocess
import time

from ...model import editor
from ...sources.github import GitHubPermissionError
from ..tree import clean_environment, systemd_environment

TASK = "Fix the failing checks within the PR's own files. Use the check output and explain the correction."
FAILURES = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
STARTED = b"PMD_CHECK_COMMAND_STARTED\n"
TOKEN = re.compile(rb"(?:github_pat_|gh[pousr]_|sk-ant-)[A-Za-z0-9_\-]+|(?i:bearer[ \t]+)[^\s]+")


def inputs(tree, gh, repo):
    path = f"/repos/{repo}/commits/{tree.item['head_sha']}"
    checks = []
    page = 1
    while True:
        result = gh.json(f"{path}/check-runs", {"filter": "latest", "per_page": 100, "page": page})
        batch = result["check_runs"]
        for run in batch:
            if run.get("conclusion") in FAILURES:
                output = run.get("output") or {}
                lines = [output.get(field) or "" for field in ("title", "summary", "text")]
                if type(run.get("id")) is int and output.get("annotations_count"):
                    try:
                        annotations = gh.paged(f"/repos/{repo}/check-runs/{run['id']}/annotations")
                    except GitHubPermissionError:
                        annotations = []
                    lines.extend(f"{a.get('path')}:{a.get('start_line')}: {a.get('message')}"
                                 for a in annotations if a.get("annotation_level") == "failure")
                checks.append({"name": run.get("name"), "url": run.get("html_url"),
                               "log_tail": "\n".join(lines)[-8000:]})
        if not batch or page * 100 >= result.get("total_count", len(batch)):
            break
        page += 1
    status = gh.json(f"{path}/status")
    checks.extend({"name": s.get("context"), "url": s.get("target_url"), "log_tail": s.get("description") or ""}
                  for s in status.get("statuses", []) if s.get("state") in ("error", "failure"))
    return dict(checks=checks, diff=tree.pr_diff())


def act(model, data, **options):
    return (model or editor.call)(TASK, data, **options)


def _run(argv, tree, env):
    timeout = tree.seconds_left()
    try:
        child = subprocess.Popen(argv, cwd=tree.path, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    except OSError:
        return None, b"Could not start the check command.\n"
    try:
        log, _ = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        log, _ = child.communicate()
        return None, log + b"\nCheck command timed out.\n"
    return child.returncode, log


def check(tree, item):
    command = item["check_command"].strip()
    if not command:
        return True, b"No check command configured.\n", ""
    env = clean_environment()
    direct = ["/bin/sh", "-c", command]
    network_note = ""
    if not item["check_network"]:
        binary = shutil.which("systemd-run", path=env["PATH"])
        if binary:
            # The user manager has its own environment. Clear it inside the
            # service so it cannot pass credentials on to the check command.
            service = [binary, "--user", "--pipe", "--wait", "--collect", "-p", "PrivateNetwork=yes",
                       "-p", f"RuntimeMaxSec={tree.seconds_left()}s", f"--working-directory={tree.path}",
                       "/usr/bin/env", "-i", *(f"{key}={value}" for key, value in env.items()),
                       "/bin/sh", "-c", 'printf "PMD_CHECK_COMMAND_STARTED\\n"; exec /bin/sh -c "$1"', "check", command]
            code, log = _run(service, tree, systemd_environment(env))
            if STARTED in log or code == 0 or time.monotonic() >= tree.deadline:
                return code == 0, TOKEN.sub(b"[redacted]", log.replace(STARTED, b"", 1)), network_note
        network_note = "network not isolated"
    code, log = _run(direct, tree, env)
    return code == 0, TOKEN.sub(b"[redacted]", log), network_note
