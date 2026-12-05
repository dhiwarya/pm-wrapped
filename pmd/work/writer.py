"""GitHub writes limited to the work agent's recorded actions."""

import json
import os
import re
import stat
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx

from ..data import work
from ..sources.github import API, API_HOST
from .decide import repository_ok


class WriteRefused(ValueError):
    pass


class PostError(RuntimeError):
    def __init__(self, message, *, status=None):
        super().__init__(message)
        self.status = status


REQUESTS = {
    "review_reply": ("POST", "pulls/{number}/comments/{comment}/replies", 201, "PR"),
    "comment": ("POST", "issues/{number}/comments", 201, None),
    "draft": ("POST", "pulls", 201, "ISSUE"),
    "request_review": ("POST", "pulls/{number}/requested_reviewers", 201, "PR"),
    "update_branch": ("PUT", "pulls/{number}/update-branch", 202, "PR"),
    "merge": ("PUT", "pulls/{number}/merge", 200, "PR"),
    "delete_branch": ("DELETE", "git/refs/heads/{branch}", 204, "PR"),
}


def write_token_available(data_dir: Path):
    path = data_dir / "secrets" / "github-write-token"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size > 0


def write_item(conn, item_id):
    item = work.agent_item(conn, item_id)
    if not item or item["number"] < 1 or not repository_ok(item["repository"]):
        raise WriteRefused("The repository is outside the agent's enabled sources.")
    owners, _ = work.owner_logins(conn, item["project_id"])
    details = json.loads(item["details"])
    if not details.get("active") or item["kind"] not in ("PR", "ISSUE") or not (
        item["author_raw"].lower() in owners and not details.get("fork") if item["kind"] == "PR"
        else owners.intersection(details.get("owner_logins", ()))
    ):
        raise WriteRefused("The target is outside the owner's work items.")
    control = work.agent_control(conn, item)
    if control["paused"] or control["owner_takes"]:
        raise WriteRefused("The work agent is paused or the owner took this item.")
    return item


class GitHubWriter:
    def __init__(self, conn, data_dir: Path, *, transport=None, timeout=30):
        self._conn = conn
        self._token_file = data_dir / "secrets" / "github-write-token"
        self._transport = transport
        self._timeout = timeout

    def _item(self, action_id, item_id, kind=None):
        action = self._conn.execute("SELECT 1 FROM agent_action WHERE id = ? AND work_item_id = ?",
                                    (action_id, item_id)).fetchone()
        if not action:
            raise WriteRefused("Write request is missing its item's recorded action.")
        item = write_item(self._conn, item_id)
        if kind and item["kind"] != kind:
            raise WriteRefused("The work item has the wrong kind for this request.")
        return item

    def _send(self, action_id, item, operation, data=None, *, comment_id=None, reader=None):
        if operation not in REQUESTS:
            raise WriteRefused("Only the fixed GitHub API requests are allowed.")
        method, route, accepted, kind = REQUESTS[operation]
        fresh = self._item(action_id, item["id"], kind)
        if fresh["repository"] != item["repository"] or fresh["number"] != item["number"]:
            raise WriteRefused("The write target changed.")
        if operation == "merge" and (not fresh["merge_approved"] or any(fresh[key] != item[key] for key in (
            "base", "head", "head_sha", "draft", "details", "mode", "merge_method", "merge_wait_minutes", "merge_exclude_bases",
        ))):
            raise WriteRefused("The PR or its merge settings changed before merging.")
        if operation == "review_reply" and (type(comment_id) is not int or comment_id < 1):
            raise WriteRefused("A review comment ID is required.")
        branch = self._deletable_branch(action_id, fresh, reader) if operation == "delete_branch" else ""
        path = f"/repos/{item['repository']}/" + route.format(number=item["number"], comment=comment_id, branch=branch)
        if not write_token_available(self._token_file.parent.parent):
            raise WriteRefused("GitHub write token is unavailable.")
        with self._token_file.open(encoding="utf-8") as stream:
            version = work.token_version(os.fstat(stream.fileno()))
            token = stream.read().strip()
        if not token:
            raise WriteRefused("GitHub write token is empty.")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "pm-dash", "Authorization": f"Bearer {token}"}
        with httpx.Client(base_url=API, headers=headers, transport=self._transport, follow_redirects=False,
                          trust_env=False, timeout=self._timeout) as client:
            request = client.build_request(method, path, json=data)
            if request.url.scheme != "https" or request.url.host != API_HOST or request.url.raw_path != path.encode():
                raise WriteRefused("Only the fixed GitHub API paths are allowed.")
            try:
                response = client.send(request)
            except httpx.HTTPError:
                work.log_request(self._conn, action_id=action_id, method=method, host=API_HOST, path=path, status=None)
                raise PostError("GitHub write could not be reached.") from None
        work.log_request(self._conn, action_id=action_id, method=method, host=API_HOST,
                         path=path, status=response.status_code)
        if expiry := response.headers.get("github-authentication-token-expiration"):
            try:
                expires = date.fromisoformat(expiry[:10]).isoformat()
                (self._token_file.parent.parent / "github-write-expiry.json").write_text(
                    json.dumps(dict(version=version, expires=expires)), encoding="utf-8")
            except (OSError, ValueError):
                pass
        if response.status_code != accepted:
            message = f"GitHub refused the write ({response.status_code})."
            if operation in ("request_review", "update_branch", "merge", "delete_branch"):
                try:
                    result = response.json()
                except ValueError:
                    result = None
                if isinstance(result, dict) and isinstance(result.get("message"), str):
                    message += " " + result["message"].replace(token, "[redacted]")
            raise PostError(message, status=response.status_code)
        if accepted in (202, 204):
            return
        try:
            result = response.json()
        except ValueError:
            raise PostError("GitHub did not return the created object.") from None
        if not isinstance(result, dict):
            raise PostError("GitHub did not return the created object.")
        return result

    def reply(self, action_id, item_id, comment_id, body, *, reader=None):
        item = self._item(action_id, item_id, "PR")
        if type(comment_id) is not int or comment_id < 1 or not body.startswith("PMD agent:"):
            raise WriteRefused("A review comment ID and PMD agent attribution are required.")
        existing = self._conn.execute("SELECT 1 FROM work_event WHERE work_item_id = ? AND kind = 'REVIEW_COMMENT' "
                                      "AND github_id = ?", (item_id, f"review_comments:{comment_id}")).fetchone()
        if not existing:
            repo = f"/repos/{item['repository']}"
            comment = reader.json(f"{repo}/pulls/comments/{comment_id}") if reader else {}
            if comment.get("pull_request_url") != f"{API}{repo}/pulls/{item['number']}":
                raise WriteRefused("The review comment does not belong to this pull request.")
        return self._send(action_id, item, "review_reply", {"body": body}, comment_id=comment_id)

    def comment(self, action_id, item_id, body):
        item = self._item(action_id, item_id)
        if not body.startswith("PMD agent:"):
            raise WriteRefused("PMD agent attribution is required.")
        return self._send(action_id, item, "comment", {"body": body})

    def open_draft(self, action_id, item_id, *, head, base, title, body, draft=True):
        item = self._item(action_id, item_id, "ISSUE")
        prefix = item["branch_prefix"]
        if (draft is not True or not prefix or not head.startswith(prefix) or head == prefix or head == base
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", head) or ".." in head
                or not re.search(rf"(?im)^Closes[ \t]+#{item['number']}[ \t]*$", body)):
            raise WriteRefused("A draft must use the source's branch prefix and close this owner issue.")
        return self._send(action_id, item, "draft", dict(head=head, base=base, title=title, body=body, draft=True))

    def request_review(self, action_id, item_id, reviewers):
        item = self._item(action_id, item_id, "PR")
        if item["rerequest_review"]:
            return self._send(action_id, item, "request_review", {"reviewers": reviewers})

    def update_branch(self, action_id, item_id, sha):
        item = self._item(action_id, item_id, "PR")
        if not sha or sha != item["head_sha"]:
            raise WriteRefused("The PR head changed before the branch update.")
        return self._send(action_id, item, "update_branch", {"expected_head_sha": sha})

    def merge_pull(self, action_id, item):
        return self._send(action_id, item, "merge", {"sha": item["head_sha"], "merge_method": item["merge_method"].lower()})

    def delete_merged_branch(self, action_id, item_id, *, reader):
        item = self._item(action_id, item_id, "PR")
        return self._send(action_id, item, "delete_branch", reader=reader)

    def _deletable_branch(self, action_id, item, reader):
        action = self._conn.execute("SELECT kind, result, branch, start_sha FROM agent_action WHERE id = ?",
                                    (action_id,)).fetchone()
        branch = item["head"]
        if (reader is None or not item["delete_branch"] or action["kind"] != "MERGE" or action["result"] != "MERGED"
                or action["branch"] != branch or branch == item["base"] or not action["start_sha"]
                or action["start_sha"] != item["head_sha"]
                or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch) or ".." in branch or "@{" in branch
                or branch == "@" or any(not part or part.startswith(".") or part.endswith(".lock")
                                        for part in branch.split("/")) or branch.endswith(".")):
            raise WriteRefused("The merged PR's branch is outside the allowed delete targets.")
        path = f"/repos/{item['repository']}"
        default = reader.json(path).get("default_branch")
        if not default or branch == default:
            raise WriteRefused("GitHub did not confirm that the head differs from the default branch.")
        for pull in reader.paged(f"{path}/pulls", {"state": "all", "base": branch}, max_pages=None):
            base = pull.get("base") or {}
            if (pull.get("number") != item["number"] and base.get("ref") == branch
                    and ((base.get("repo") or {}).get("full_name") or item["repository"]).lower() == item["repository"].lower()):
                raise WriteRefused("Another pull request uses this branch as its base.")
        remote = reader.json(f"{path}/branches/{quote(branch, safe='')}")
        if (remote.get("name") != branch or remote.get("protected") is not False
                or (remote.get("commit") or {}).get("sha") != action["start_sha"]):
            raise WriteRefused("GitHub did not confirm the unchanged, unprotected head branch.")
        fresh = write_item(self._conn, item["id"])
        if not fresh["delete_branch"] or any(fresh[key] != item[key] for key in ("repository", "base", "head", "head_sha")):
            raise WriteRefused("The delete target changed.")
        return quote(branch, safe="/")
