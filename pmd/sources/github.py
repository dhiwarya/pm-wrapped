"""The GitHub client: ``GET`` only, to ``api.github.com`` only (Part 3 §11-3).

There is no method that sends anything else, and the REST API is used rather than
GraphQL because GraphQL needs POST. Every request is logged by the caller's hook.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, current_thread

import httpx

API_HOST = "api.github.com"
API = f"https://{API_HOST}"


class GitHubError(RuntimeError):
    pass


class GitHubRateLimit(GitHubError):
    def __init__(self, reset_at: str | None, retry_after: str | None) -> None:
        super().__init__("GitHub rate limit reached")
        self.reset_at = int(reset_at) if reset_at and reset_at.isascii() and reset_at.isdecimal() else None
        self.retry_after = int(retry_after) if retry_after and retry_after.isascii() and retry_after.isdecimal() else None

    def delay(self, now: datetime) -> float:
        if self.retry_after is not None:
            return max(1, self.retry_after)
        if self.reset_at is not None:
            return max(1, self.reset_at - now.timestamp())
        return 60


class GitHubPermissionError(GitHubError):
    pass


class GitHubNotFound(GitHubError):
    pass


def login(user):
    return ((user or {}).get("login") or "").lower()


def owner_pull(pr, owners):
    head = (pr.get("head") or {}).get("repo") or {}
    base = (pr.get("base") or {}).get("repo") or {}
    same_repository = head.get("full_name") and base.get("full_name")
    from_fork = head["full_name"].lower() != base["full_name"].lower() if same_repository else head.get("fork")
    return login(pr.get("user")) in owners and not from_fork


def owner_issue(issue, owners):
    return any(login(assignee) in owners for assignee in issue.get("assignees") or ()) or login(issue.get("assignee")) in owners


def review_owed(pr, owners):
    return login(pr.get("user")) not in owners and any(login(reviewer) in owners for reviewer in pr.get("requested_reviewers") or ())


class ReadOnlyGitHub:
    def __init__(self, token: str | None, *, log: Callable[[str, str, str, int | None], None] | None = None,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0) -> None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "pm-dash"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.Client(base_url=API, headers=headers, timeout=timeout, transport=transport, follow_redirects=False)
        self._log = log or (lambda *a: None)
        self._owner = current_thread()
        self._pending_log = SimpleQueue()
        self._lock = Lock()
        self._cached = None
        self._read = {}
        self._keep_cache = False
        self._cache_changed = False
        self._rate_limit = None

    @property
    def rate_limit(self) -> GitHubRateLimit | None:
        with self._lock:
            return self._rate_limit

    def load_cache(self, path: Path, *, keep: bool = False) -> None:
        with self._lock:
            self._keep_cache = keep
            try:
                self._cached = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._cached = {}

    def save_cache(self, path: Path) -> None:
        with self._lock:
            if self._keep_cache and not self._cache_changed:
                return
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(self._cached if self._keep_cache else self._read), encoding="utf-8")
            temp.replace(path)
            self._cache_changed = False

    def _remember(self, key, entry):
        with self._lock:
            if self._keep_cache:
                previous = self._cached.pop(key, None)
                if entry is not None:
                    self._cached[key] = entry
                # Full reads also cache per-commit and time-filtered URLs.
                while len(self._cached) > 4096:
                    del self._cached[next(iter(self._cached))]
                self._cache_changed |= entry != previous
            elif entry is not None:
                self._read[key] = entry

    def _log_request(self, path: str, status: int | None) -> None:
        entry = ("GET", API_HOST, path, status)
        if current_thread() is self._owner:
            self._log(*entry)
        else:
            self._pending_log.put(entry)

    def flush_log(self) -> None:
        if current_thread() is self._owner:
            while True:
                try:
                    entry = self._pending_log.get_nowait()
                except Empty:
                    break
                self._log(*entry)

    def close(self) -> None:
        try:
            self.flush_log()
        finally:
            self._client.close()

    def get(self, path: str, params: dict | None = None) -> httpx.Response:
        if not path.startswith("/") or "://" in path or path.startswith("//"):
            raise ValueError("GitHub paths must be relative to the API host")
        request = self._client.build_request("GET", path, params=params)
        if request.method != "GET" or request.url.host != API_HOST:
            raise ValueError("Only GET requests to api.github.com are allowed")
        key = str(request.url)
        with self._lock:
            cache_enabled = self._cached is not None
            saved = self._cached.get(key) if cache_enabled else None
        if saved:
            request.headers["If-None-Match"] = saved["etag"]
        try:
            response = self._client.send(request)
        except httpx.HTTPError as exc:
            self._log_request(path, None)
            raise GitHubError(f"GitHub could not be reached: {exc.__class__.__name__}") from None
        self._log_request(path, response.status_code)
        if response.status_code == 401:
            raise GitHubError("GitHub refused the token (401)")
        retry_after = response.headers.get("retry-after")
        if response.status_code == 429 or (response.status_code == 403 and (
                response.headers.get("x-ratelimit-remaining") == "0" or retry_after is not None)):
            error = GitHubRateLimit(response.headers.get("x-ratelimit-reset"), retry_after)
            with self._lock:
                self._rate_limit = error
            raise error
        if response.status_code == 403 and "resource not accessible" in response.text.lower():
            raise GitHubPermissionError(f"GitHub denied read access to {path}")
        if response.status_code == 404:
            raise GitHubNotFound(f"GitHub answered 404 for {path}")
        if response.status_code >= 400:
            raise GitHubError(f"GitHub answered {response.status_code} for {path}")
        if response.status_code == 304 and saved:
            self._remember(key, saved)
            return httpx.Response(200, json=saved["body"], headers=saved["headers"], request=request)
        if cache_enabled and response.status_code == 200:
            entry = None
            if "etag" in response.headers:
                headers = {name: response.headers[name] for name in ("etag", "link") if name in response.headers}
                entry = {"etag": headers["etag"], "body": response.json(), "headers": headers}
            self._remember(key, entry)
        return response

    def json(self, path: str, params: dict | None = None):
        return self.get(path, params).json()

    def paged(self, path: str, params: dict | None = None, *, stop: Callable[[dict], bool] | None = None,
              max_pages: int | None = 10, on_page: Callable[[], None] | None = None) -> list[dict]:
        items: list[dict] = []
        params = {"per_page": 100, **(params or {})}
        page = 1
        while max_pages is None or page <= max_pages:
            response = self.get(path, {**params, "page": page})
            batch = response.json()
            if not isinstance(batch, list):
                raise GitHubError(f"Unexpected list response for {path}")
            if on_page is not None:
                on_page()
            for item in batch:
                if stop and stop(item):
                    return items
                items.append(item)
            if "next" not in response.links and len(batch) < params["per_page"]:
                break
            page += 1
        return items


def checks_state(gh: ReadOnlyGitHub, repo: str, sha: str) -> str:
    path = f"/repos/{repo}/commits/{sha}"
    runs = []
    page = 1
    while True:
        response = gh.get(f"{path}/check-runs", {"filter": "latest", "per_page": 100, "page": page})
        payload = response.json()
        batch = payload.get("check_runs") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            raise GitHubError("GitHub returned incomplete check runs")
        runs.extend(batch)
        if "next" not in response.links and len(runs) >= payload.get("total_count", len(runs)):
            break
        if not batch:
            raise GitHubError("GitHub returned incomplete check runs")
        page += 1
    status = gh.json(f"{path}/status")
    if not isinstance(status, dict) or not isinstance(status.get("statuses"), list):
        raise GitHubError("GitHub returned incomplete commit statuses")
    # The combined state covers all contexts, including those beyond the first page.
    # GitHub also reports "pending" for zero contexts, even when check runs succeeded.
    has_statuses = bool(status["statuses"] or status.get("total_count", 0))
    combined = status.get("state") if has_statuses else None
    conclusions = {r.get("conclusion") for r in runs}
    if conclusions & {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"} or combined in ("failure", "error"):
        return "FAILING"
    if (any(r.get("status") != "completed" for r in runs) or conclusions - {"success", "skipped", "neutral"}
            or (has_statuses and combined != "success")):
        return "PENDING"
    if "success" in conclusions or combined == "success":
        return "PASSING"
    return "NONE"


def _work_comments(gh, repo, number, record, *, pull=False):
    prefix = f"/repos/{repo}"
    params = {"since": record["checked_at"]} if record.get("checked_at") else None
    fields = {"comments": (f"{prefix}/issues/{number}/comments", f"{prefix}/issues/comments")}
    if pull:
        fields["review_comments"] = (f"{prefix}/pulls/{number}/comments", f"{prefix}/pulls/comments")
    answers = {field: gh.paged(path, params, max_pages=None) for field, (path, _) in fields.items()}
    deleted = []
    for field, comment_id in record.get("verify_comments", ()):
        if field not in fields or any(str(c.get("id")) == comment_id for c in answers[field]):
            continue
        try:
            answers[field].append(gh.json(f"{fields[field][1]}/{comment_id}"))
        except GitHubNotFound:
            deleted.append(f"{field}:{comment_id}")
    return {**answers, "deleted_inputs": deleted}


PULL_STEPS = ("Listing pull requests", "Reading pull requests")
ISSUE_STEPS = ("Listing issues", "Reading issues")


def read_pull(gh: ReadOnlyGitHub, repo: str, number: int, *, owners=(), known=None, pr=None) -> dict:
    """Read one PR. A feed can supply a closed PR it already read while listing."""
    if pr is None or pr["state"] == "open" or known is not None and "merged_at" not in pr:
        # Only the individual PR endpoint reports mergeability. Use its head
        # for checks, even when the branch moved after the list request.
        pr = gh.json(f"/repos/{repo}/pulls/{number}")
    entry = {"pr": pr, "reviews": [], "requests": [], "checks": "NONE"}
    entry["reviews"] = gh.paged(f"/repos/{repo}/pulls/{number}/reviews", max_pages=None)
    if pr.get("state") == "open":
        mine = owner_pull(pr, owners)
        if mine or pr.get("requested_reviewers"):
            timeline = gh.paged(f"/repos/{repo}/issues/{number}/timeline", max_pages=None)
            entry["timeline"] = timeline
            entry["requests"] = [
                {"login": (t.get("requested_reviewer") or {}).get("login", ""), "at": t.get("created_at", "")}
                for t in timeline if t.get("event") == "review_requested"
            ]
        if mine:
            entry.update(_work_comments(gh, repo, number, known or {}, pull=True))
        head_sha = (pr.get("head") or {}).get("sha")
        if head_sha:
            try:
                entry["checks"] = checks_state(gh, repo, head_sha)
            except GitHubPermissionError:
                entry["ci_unread"] = True
            if pr.get("mergeable") is None:
                # The first GET may start GitHub's background merge calculation.
                # Only reuse the checks and reviews for the version we just read.
                latest = gh.json(f"/repos/{repo}/pulls/{number}")
                if (latest["state"] == "closed" or
                        ((latest.get("head") or {}).get("sha") == head_sha
                         and (latest.get("base") or {}).get("sha") == (pr.get("base") or {}).get("sha")
                         and latest.get("updated_at") == pr.get("updated_at"))):
                    entry["pr"] = latest
    return entry


def _read_items(gh, items, read, workers, on_done):
    try:
        if workers == 1 or not items:
            results = {}
            for done, (number, item) in enumerate(items.items(), 1):
                results[number] = read(number, item)
                gh.flush_log()
                on_done(done)
            return results

        results = dict.fromkeys(items)
        remaining = iter(items.items())
        completed = SimpleQueue()
        lock = Lock()
        first_error = None

        def read_one(number, item):
            nonlocal first_error
            with lock:
                if first_error is not None:
                    return
            try:
                result = read(number, item)
            except BaseException as exc:
                with lock:
                    if first_error is None:
                        first_error = exc
                        completed.put(None)
            else:
                completed.put((number, result))

        with ThreadPoolExecutor(max_workers=workers) as pool:
            def submit_next():
                with lock:
                    if first_error is None:
                        pair = next(remaining, None)
                        if pair is not None:
                            pool.submit(read_one, *pair)

            # Keep at most one outstanding read per worker.
            for _ in range(min(workers, len(items))):
                submit_next()
            for done in range(1, len(items) + 1):
                completion = completed.get()
                gh.flush_log()
                if completion is None:
                    break
                number, result = completion
                results[number] = result
                on_done(done)
                submit_next()

        if first_error is not None:
            raise first_error
        return results
    finally:
        gh.flush_log()


def fetch_pulls(gh: ReadOnlyGitHub, repo: str, dest: Path, *, since: datetime | None,
                 closed_window_days: int = 30, now: datetime | None = None,
                 owners=(), known_work=None, progress=lambda *_: None, workers: int = 8) -> dict:
    """Save what the run needs as JSON files under ``dest`` (Part 3 §10-2).

    Open PRs are listed every run. Closed PRs and issues are listed back to
    ``since`` (or the closed window on a baseline run). Reviews, review requests
    and checks are read for open PRs and for PRs that changed.

    ``progress(label, done, total)`` receives page counts while listing and
    object counts while reading. The total is unknown while listing.
    """
    dest.mkdir(parents=True, exist_ok=True)
    horizon = since or ((now or datetime.now(UTC)) - timedelta(days=closed_window_days))
    horizon_iso = horizon.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    listing, reading = PULL_STEPS
    pages = count(1)
    progress(listing, 0, None)
    on_page = lambda: progress(listing, next(pages), None)
    open_prs = gh.paged(f"/repos/{repo}/pulls", {"state": "open", "sort": "updated", "direction": "desc"},
                        max_pages=None, on_page=on_page)
    closed_prs = gh.paged(f"/repos/{repo}/pulls", {"state": "closed", "sort": "updated", "direction": "desc"},
                          stop=lambda p: p.get("updated_at", "") < horizon_iso, max_pages=None, on_page=on_page)
    known_work = known_work or {}
    listed = {p["number"]: p for p in closed_prs + open_prs}
    for number in sorted(known_work.keys() - listed.keys()):
        listed[number] = gh.json(f"/repos/{repo}/pulls/{number}")
    total = len(listed)
    progress(reading, 0, total)
    entries = _read_items(
        gh, listed, lambda number, pr: read_pull(gh, repo, number, owners=owners, known=known_work.get(number), pr=pr),
        workers, lambda done: progress(reading, done, total),
    )
    pulls = list(entries.values())
    (dest / "pulls.json").write_text(json.dumps(pulls), encoding="utf-8")
    return {"pulls": len(pulls), "unread_checks": sum(bool(entry.get("ci_unread")) for entry in pulls)}


def read_issue(gh, repo, issue, known):
    number = issue["number"]
    url = f"/repos/{repo}/issues/{number}"
    return {**issue, **_work_comments(gh, repo, number, known),
            "timeline": gh.paged(f"{url}/timeline", max_pages=None),
            "sub_issues": gh.paged(f"{url}/sub_issues", max_pages=None)}


def fetch_issues(gh: ReadOnlyGitHub, repo: str, dest: Path, *, since: datetime | None,
                 closed_window_days: int = 30, now: datetime | None = None,
                 owners=(), known_work=None, progress=lambda *_: None, workers: int = 8) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    horizon = since or ((now or datetime.now(UTC)) - timedelta(days=closed_window_days))
    horizon_iso = horizon.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = f"/repos/{repo}/issues"
    listing, reading = ISSUE_STEPS
    pages = count(1)
    progress(listing, 0, None)
    on_page = lambda: progress(listing, next(pages), None)
    updated = gh.paged(url, {"state": "all", "since": horizon_iso, "sort": "updated"},
                       max_pages=None, on_page=on_page)
    open_issues = gh.paged(url, {"state": "open"}, max_pages=None, on_page=on_page) if since is None else []
    mine = [i for owner in sorted(owners) for field in ("creator", "assignee") for i in gh.paged(
        url, {"state": "open", field: owner}, max_pages=None, on_page=on_page)] if since is not None else []
    issues = {i["number"]: i for i in [*open_issues, *updated, *mine] if "pull_request" not in i}
    known_work = known_work or {}
    for number in sorted(known_work.keys() - issues.keys()):
        issues[number] = gh.json(f"{url}/{number}")
    owned = {number: issue for number, issue in issues.items()
             if issue.get("state") == "open" and owner_issue(issue, owners)}
    total = len(issues)
    already_read = total - len(owned)
    progress(reading, already_read, total)
    issues.update(_read_items(
        gh, owned, lambda number, issue: read_issue(gh, repo, issue, known_work.get(number, {})),
        workers, lambda done: progress(reading, already_read + done, total),
    ))
    (dest / "issues.json").write_text(json.dumps(list(issues.values())), encoding="utf-8")
    return {"issues": len(issues)}


def fetch_repo(gh: ReadOnlyGitHub, repo: str, dest: Path, *, since: datetime | None,
                 closed_window_days: int = 30, now: datetime | None = None,
               owners=(), known_work=None, progress=lambda *_: None, workers: int = 8) -> dict:
    known_work = known_work or {}
    args = dict(since=since, closed_window_days=closed_window_days, now=now, owners=owners, progress=progress, workers=workers)
    return {**fetch_pulls(gh, repo, dest, **args, known_work=known_work.get("PULLS")),
            **fetch_issues(gh, repo, dest, **args, known_work=known_work.get("ISSUES"))}


def recent_prs(gh: ReadOnlyGitHub, repo: str, limit: int = 200) -> list[dict]:
    """For onboarding: titles, authors, branches and reviewers of recent PRs."""
    prs = gh.paged(f"/repos/{repo}/pulls", {"state": "all", "sort": "updated", "direction": "desc"}, max_pages=max(1, limit // 100))
    return prs[:limit]


def read_token(path: Path) -> str | None:
    if not path.exists():
        return None
    token = path.read_text(encoding="utf-8").strip()
    return token or None
