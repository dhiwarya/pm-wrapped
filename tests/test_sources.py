"""The git and GitHub clients (Part 3 §10-2, §11-3; property test PR-11)."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event, get_ident
from time import monotonic, sleep

import httpx
import pytest

from pmd.sources import git
from pmd.sources.github import API_HOST, PULL_STEPS, GitHubError, GitHubRateLimit, ReadOnlyGitHub, fetch_issues, fetch_pulls

from .fixtures import make_aidlc_repo


def test_mirror_and_export_leave_out_agent_files_secrets_and_binaries(tmp_path):
    repo = make_aidlc_repo(tmp_path / "repo")
    mirror = tmp_path / "mirrors" / "1.git"
    git.ensure_mirror(str(repo), mirror)
    assert git.default_branch(mirror) == "main"
    assert {"unit/alpha", "unit/beta", "main"} <= set(git.branches(mirror))
    sha, when = git.head(mirror, "main")
    exported = git.export(mirror, sha, tmp_path / "out")
    files = set(exported.files)
    assert "aidlc-docs/aidlc-state.md" in files and "plan/wbs.csv" in files
    skipped = dict(exported.skipped)
    assert skipped["CLAUDE.md"] == "agent instruction file"
    assert skipped[".claude/settings.json"] == "excluded folder"
    assert skipped[".env"] == "looks like a secret"
    assert skipped["assets/logo.png"] == "binary"
    assert not (tmp_path / "out" / "CLAUDE.md").exists()
    only = git.export(mirror, sha, tmp_path / "out2", ["aidlc-docs", "missing/path"])
    assert all(f.startswith("aidlc-docs/") for f in only.files)
    git.ensure_mirror(str(repo), mirror)  # second time: fetch


def test_a_folder_that_is_not_a_git_repository_is_refused(tmp_path):
    (tmp_path / "plain").mkdir()
    with pytest.raises(git.GitError, match="Make it a git repository first"):
        git.ensure_mirror(str(tmp_path / "plain"), tmp_path / "m.git")


def test_github_repo_of():
    assert git.github_repo_of("https://github.com/acme/widgets.git") == "acme/widgets"
    assert git.github_repo_of("https://github.com/acme/widgets") == "acme/widgets"
    assert git.github_repo_of("https://gitlab.com/acme/widgets") == ""


def test_github_client_sends_get_only_to_the_api_host():
    seen = []

    def handler(request: httpx.Request):
        seen.append((request.method, request.url.host, request.headers.get("authorization")))
        return httpx.Response(200, json=[])

    logged = []
    gh = ReadOnlyGitHub("t0ken", log=lambda *a: logged.append(a), transport=httpx.MockTransport(handler))
    assert gh.paged("/repos/acme/widgets/pulls") == []
    assert seen == [("GET", API_HOST, "Bearer t0ken")]
    assert logged[0][:3] == ("GET", API_HOST, "/repos/acme/widgets/pulls")
    for bad in ("https://evil.example/x", "//evil.example/x", "repos/x"):
        with pytest.raises(ValueError):
            gh.get(bad)
    assert not hasattr(gh, "post") and not hasattr(gh, "request")
    assert "t0ken" not in repr(logged)


def test_github_errors_are_reported_not_raised_raw():
    gh = ReadOnlyGitHub("bad", transport=httpx.MockTransport(lambda r: httpx.Response(401, json={})))
    with pytest.raises(GitHubError, match="refused the token"):
        gh.get("/repos/acme/widgets/pulls")


def test_parallel_pulls_keep_order_and_log_each_request_on_the_caller(tmp_path):
    repo = "example-fixtures/demo"
    url = f"/repos/{repo}/pulls"
    pulls = {number: {"number": number, "state": "open"} for number in range(20, 0, -1)}
    caller = get_ident()

    def fetch(workers):
        seen, logged, progress = [], [], []

        def handler(request):
            path = request.url.path
            sleep(0.015)
            seen.append(("GET", API_HOST, path, 200))
            if path == url:
                return httpx.Response(200, json=list(pulls.values()) if request.url.params["state"] == "open" else [])
            if path.endswith("/reviews"):
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=pulls[int(path.split("/")[-1])])

        def log(*entry):
            assert get_ident() == caller
            logged.append(entry)

        def report(*event):
            assert get_ident() == caller
            progress.append(event)

        dest = tmp_path / str(workers)
        with closing(ReadOnlyGitHub(None, log=log, transport=httpx.MockTransport(handler))) as gh:
            started = monotonic()
            assert fetch_pulls(gh, repo, dest, since=None, progress=report, workers=workers) == {
                "pulls": 20, "unread_checks": 0,
            }
            elapsed = monotonic() - started
            assert Counter(logged) == Counter(seen)
        assert len(logged) == len(seen) == 42
        assert progress == [(PULL_STEPS[0], page, None) for page in range(3)] + [
            (PULL_STEPS[1], done, 20) for done in range(21)
        ]
        return (dest / "pulls.json").read_bytes(), elapsed

    serial, serial_time = fetch(1)
    parallel, parallel_time = fetch(8)
    assert parallel == serial
    assert parallel_time < serial_time / 2


def test_parallel_pulls_stop_after_a_rate_limit_and_flush_in_flight_requests(tmp_path):
    repo = "example-fixtures/demo"
    url = f"/repos/{repo}/pulls"
    caller = get_ident()
    both_started = Barrier(2, timeout=5)
    rate_logged = Event()
    started, logged = [], []

    def handler(request):
        path = request.url.path
        if path == url:
            pulls = [{"number": number, "state": "open"} for number in range(1, 21)]
            return httpx.Response(200, json=pulls if request.url.params["state"] == "open" else [])
        if path == f"{url}/2/reviews":
            return httpx.Response(200, json=[])
        number = int(path.split("/")[-1])
        started.append(number)
        both_started.wait()
        if number == 1:
            return httpx.Response(429, headers={"retry-after": "5"})
        assert rate_logged.wait(timeout=5)
        return httpx.Response(200, json={"number": number, "state": "open"})

    def log(method, host, path, status):
        assert get_ident() == caller
        logged.append((path, status))
        if status == 429:
            rate_logged.set()

    with closing(ReadOnlyGitHub(None, log=log, transport=httpx.MockTransport(handler))) as gh:
        with pytest.raises(GitHubRateLimit) as caught:
            fetch_pulls(gh, repo, tmp_path, since=None, workers=2)
        assert caught.value is gh.rate_limit
        assert caught.value.retry_after == 5
        assert logged == [(url, 200), (url, 200), (f"{url}/1", 429), (f"{url}/2", 200), (f"{url}/2/reviews", 200)]
    assert sorted(started) == [1, 2]
    assert not (tmp_path / "pulls.json").exists()


def test_worker_request_logs_are_flushed_on_close():
    caller = get_ident()
    logged = []
    path = "/repos/example-fixtures/demo"
    with closing(ReadOnlyGitHub(None, log=lambda *a: logged.append((get_ident(), a)),
                                transport=httpx.MockTransport(lambda _: httpx.Response(200)))) as gh:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(gh.get, path).result()
            pool.submit(gh.flush_log).result()
        assert logged == []
    assert logged == [(caller, ("GET", API_HOST, path, 200))]


def test_owned_issue_reads_run_in_parallel_and_keep_list_order(tmp_path):
    repo = "example-fixtures/demo"
    url = f"/repos/{repo}/issues"
    owner = {"login": "invented"}
    issues = [
        {"number": 3, "state": "open", "assignee": owner},
        {"number": 1, "state": "open"},
        {"number": 4, "state": "open", "assignee": owner},
        {"number": 2, "state": "closed", "assignee": owner},
    ]
    both_reading = Barrier(2, timeout=5)

    def handler(request):
        path = request.url.path
        if path == url:
            return httpx.Response(200, json=issues)
        number, field = path.removeprefix(f"{url}/").split("/")
        assert number in {"3", "4"}
        if field == "comments":
            both_reading.wait()
        return httpx.Response(200, json=[])

    with closing(ReadOnlyGitHub(None, transport=httpx.MockTransport(handler))) as gh:
        assert fetch_issues(gh, repo, tmp_path, since=None, owners={"invented"}, workers=2) == {"issues": 4}
    saved = json.loads((tmp_path / "issues.json").read_text())
    assert [issue["number"] for issue in saved] == [3, 1, 4, 2]
    assert [issue["number"] for issue in saved if "timeline" in issue] == [3, 4]
