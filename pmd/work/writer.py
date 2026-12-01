"""The three GitHub HTTP writes allowed by Part 3 §11-3."""

import json
import os
import re
import stat
from datetime import date
from pathlib import Path

import httpx

from ..data import work
from ..sources.github import API, API_HOST
from .decide import repository_ok


class WriteRefused(ValueError):
    pass


class PostError(RuntimeError):
    pass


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

    def _post(self, action_id, item, operation, data, *, comment_id=None):
        fresh = self._item(action_id, item["id"], item["kind"])
        if fresh["repository"] != item["repository"] or fresh["number"] != item["number"]:
            raise WriteRefused("The write target changed.")
        paths = {
            "review_reply": f"pulls/{item['number']}/comments/{comment_id}/replies",
            "comment": f"issues/{item['number']}/comments",
            "draft": "pulls",
        }
        path = f"/repos/{item['repository']}/{paths[operation]}"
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
            request = client.build_request("POST", path, json=data)
            if request.url.scheme != "https" or request.url.host != API_HOST or request.url.path != path:
                raise WriteRefused("Only the fixed GitHub API paths are allowed.")
            try:
                response = client.send(request)
            except httpx.HTTPError:
                work.log_request(self._conn, action_id=action_id, method="POST", host=API_HOST, path=path, status=None)
                raise PostError("GitHub write could not be reached.") from None
        work.log_request(self._conn, action_id=action_id, method="POST", host=API_HOST,
                         path=path, status=response.status_code)
        if expiry := response.headers.get("github-authentication-token-expiration"):
            try:
                expires = date.fromisoformat(expiry[:10]).isoformat()
                (self._token_file.parent.parent / "github-write-expiry.json").write_text(
                    json.dumps(dict(version=version, expires=expires)), encoding="utf-8")
            except (OSError, ValueError):
                pass
        if response.status_code != 201:
            raise PostError(f"GitHub refused the write ({response.status_code}).")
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
        return self._post(action_id, item, "review_reply", {"body": body}, comment_id=comment_id)

    def comment(self, action_id, item_id, body):
        item = self._item(action_id, item_id)
        if not body.startswith("PMD agent:"):
            raise WriteRefused("PMD agent attribution is required.")
        return self._post(action_id, item, "comment", {"body": body})

    def open_draft(self, action_id, item_id, *, head, base, title, body, draft=True):
        item = self._item(action_id, item_id, "ISSUE")
        prefix = item["branch_prefix"]
        if (draft is not True or not prefix or not head.startswith(prefix) or head == prefix or head == base
                or not re.fullmatch(r"[A-Za-z0-9_./-]+", head) or ".." in head
                or not re.search(rf"(?im)^Closes[ \t]+#{item['number']}[ \t]*$", body)):
            raise WriteRefused("A draft must use the source's branch prefix and close this owner issue.")
        return self._post(action_id, item, "draft", dict(head=head, base=base, title=title, body=body, draft=True))
