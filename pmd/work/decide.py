"""Pure WK-3 selection and the protected-path and diff rules."""

import fnmatch
import json
import re
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from ..sources.git import EXCLUDED_NAMES, SECRET_NAME

INPUT_KINDS = {"REVIEW", "REVIEW_COMMENT", "COMMENT"}
ORDER = {"CHAT": -1, "ANSWER": 0, "SEND_REPLY": 1, "RESOLVE_CONFLICT": 2, "APPLY_INPUT": 3, "FIX_CHECKS": 4,
         "UPDATE_BRANCH": 5, "MERGE": 6}
GITHUB_ACTIONS = {"UPDATE_BRANCH", "MERGE"}
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
CI_FILES = {".gitlab-ci.yml", ".gitlab-ci.yaml", ".travis.yml", "azure-pipelines.yml", "azure-pipelines.yaml",
            "bitbucket-pipelines.yml", "appveyor.yml", "jenkinsfile", ".drone.yml", ".drone.yaml", "buildspec.yml",
            "buildspec.yaml", ".woodpecker.yml", ".woodpecker.yaml", "cloudbuild.yaml", "cloudbuild.yml"}
PROTECTED_DIRS = {".github", ".claude", ".kiro", ".circleci", ".buildkite", ".woodpecker", "ci", "migrations",
                  "flyway", "liquibase"}
LOCK_FILES = {"package-lock.json", "npm-shrinkwrap.json", "go.sum", "gemfile.lock", "composer.lock",
              "packages.lock.json", "gradle.lockfile", "flake.lock", "mix.lock", "pubspec.lock",
              "bun.lockb", "pnpm-lock.yaml", "deno.lock", "podfile.lock"}


CREDENTIAL = re.compile(
    rb"(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{16,}|"
    rb"sk-(?:(?:proj|ant)-)?[A-Za-z0-9_-]{16,}|"
    rb'"(?:access_token|refresh_token|id_token)"\s*:\s*"[^"\r\n]{20,}"|'
    rb"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|"
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
)
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def repository_ok(repo):
    return bool(REPOSITORY.fullmatch(repo) and not {".", ".."}.intersection(repo.split("/")))


def pull_repository(pr, repo):
    return all(((pr.get(side) or {}).get("repo") or {}).get("full_name", "").lower() == repo.lower()
               for side in ("head", "base"))


def choose_action(item, events, *, has_chat=False, has_answer=False, has_reply=False, waiting=False, control):
    if control["paused"] or control["owner_takes"]:
        return None
    if has_chat:
        return "CHAT"
    if has_answer:
        return "ANSWER"
    if has_reply:
        return "SEND_REPLY"
    if waiting:
        return None
    if item["merge_state"] == "CONFLICT":
        return "RESOLVE_CONFLICT"
    if events:
        return "APPLY_INPUT"
    if item["checks_state"] == "FAILING":
        return "FIX_CHECKS"
    return None


def merge_hold(item, details, now):
    if item["mode"] == "OFF" or not item["merge_approved"]:
        return "Merging is off for this repository"
    if item["draft"]:
        return "Waiting for the PR to leave draft"
    if details.get("changes_requested"):
        return "Waiting for reviewers who requested changes"
    if not details.get("approved_head") or not item["head_sha"] or not details.get("approved_at"):
        return "Waiting for an approval on the latest commit"
    if not details.get("mergeable") or details.get("raw_merge_status") not in ("clean", "unstable", "has_hooks"):
        return "Waiting for GitHub: required checks or branch rules"
    if any(fnmatch.fnmatchcase(item["base"], pattern) for pattern in json.loads(item["merge_exclude_bases"])):
        return f"Merging into {item['base']} is excluded"
    minutes = item["merge_wait_minutes"]
    try:
        at = datetime.fromisoformat(details["approved_at"])
    except ValueError:
        return "Waiting for an approval on the latest commit"
    if at.tzinfo is None:
        return "Waiting for an approval on the latest commit"
    ready = at + timedelta(minutes=minutes)
    if now < ready:
        return f"Merges at {ready.astimezone(now.tzinfo):%H:%M} ({minutes} minutes after the approval)"
    return ""


def pending_inputs(events, *, owners, dismissed, deleted):
    return [event for event in events if event["kind"] in INPUT_KINDS and not event["handled_by_action_id"]
            and (event["actor_raw"].lower() not in owners or event.get("doubt_questions")) and str(event["id"]) not in dismissed
            and event["github_id"] not in dismissed and event["github_id"] not in deleted
            and event["body"].strip() and not event.get("agent_reply")]


def blocked_before_action(*, kind, fork, stacked, events, attempts, budget, max_attempts=2, provider="claude"):
    if fork:
        return "RULE", "R-W1 fork", "The pull request is from another repository."
    if stacked and kind != "CHAT":
        return None
    if kind != "CHAT" and any(not event["trusted"] for event in events):
        return "RULE", "R-W6 case 4", "An input came from outside the project team."
    if provider == "claude" and budget < 0.01:
        return "LIMIT", "R-W6 case 9", "The remaining action budget is below one cent."
    if kind != "CHAT" and attempts >= max_attempts:
        return ("CHECKS" if kind in ("FIX_CHECKS", "WORK_ISSUE") else "UNSURE"), "R-W8", "Today's attempt limit was reached."
    return None


def _patch_path(header):
    if header.startswith(b'"') and header.endswith(b'"'):
        escapes = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}

        def unquote(match):
            value = match[1]
            return bytes([int(value, 8)]) if len(value) == 3 else escapes.get(value, value)

        header = re.sub(rb"\\([0-7]{3}|.)", unquote, header[1:-1])
    return header.removeprefix(b"b/")


def credential_in_diff(patch):
    """Return the path and new-file line of the first matching addition."""
    path, number = b"", None
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            path, number = b"", None
        elif number is None and line.startswith(b"+++ "):
            path = _patch_path(line[4:].removesuffix(b"\t"))
        elif match := HUNK.match(line):
            number = int(match[1])
        elif path and number is not None and line[:1] in (b" ", b"+"):
            if line.startswith(b"+") and CREDENTIAL.search(line[1:]):
                name = CREDENTIAL.sub(b"[redacted]", path).decode("utf-8", "backslashreplace")
                return re.sub(r"[\x00-\x1f\x7f]", lambda char: f"\\x{ord(char[0]):02x}", name), number
            number += 1
    return None


def protected_paths(paths, settings):
    extra = json.loads(settings["protected_paths"])
    if not isinstance(extra, list) or any(not isinstance(pattern, str) for pattern in extra):
        raise ValueError("protected_paths must be a JSON list of patterns")
    return sorted(path for path in paths if protected_path(path, extra))


def protected_path(path, extra=()):
    parts = PurePosixPath(path).parts
    if not parts:
        return True
    name = parts[-1].lower()
    return (".pmd-input" in parts or bool(PROTECTED_DIRS.intersection(part.lower() for part in parts))
            or name in {file.lower() for file in EXCLUDED_NAMES}
            or name in CI_FILES or name in LOCK_FILES or name.endswith(".lock") or bool(SECRET_NAME.search(name))
            or any(fnmatch.fnmatchcase(path, pattern)
                   or fnmatch.fnmatchcase(path, pattern.removeprefix("**/"))
                   or path.startswith(pattern.rstrip("/") + "/")
                   or ("/" not in pattern and any(fnmatch.fnmatchcase(part, pattern) for part in parts))
                   for pattern in extra))


def diff_rule(changes, allowed, *, max_files, max_lines):
    if outside := sorted(changes.keys() - allowed):
        return "Changed files outside the action's scope: " + ", ".join(outside)
    if any(lines is None for lines in changes.values()):
        return "The diff contains a binary change with no countable line total."
    if len(changes) > max_files or sum(changes.values()) > max_lines:
        return f"The diff exceeds {max_files} files or {max_lines} changed lines."
    return ""
