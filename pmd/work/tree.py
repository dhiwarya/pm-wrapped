"""The agent's separate clones, sparse work trees, and one-ref fast-forward push."""

import math
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import quote

from ..data import work
from ..sources.git import GitError, SECRET_NAME
from ..sources.github import login
from .decide import pull_repository, repository_ok
from .writer import WriteRefused, write_item, write_token_available

SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
KEY = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
SPARSE = b"""/*
!CLAUDE.md
!CLAUDE.local.md
!AGENTS.md
!.mcp.json
!.claude/
!.kiro/
!.pmd-input/
"""


class HeadMoved(GitError):
    pass


class BranchRefused(GitError):
    pass


def clean_environment():
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "LOGNAME", "TZ")
           if key in os.environ}
    env.setdefault("PATH", os.defpath)
    return env


def systemd_environment(env):
    """The environment for calling ``systemd-run --user`` itself: it needs the user manager's bus.

    The unit's own environment is still cleared with ``env -i``.
    """
    return {**env, **{key: os.environ[key] for key in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
                      if key in os.environ}}


class WorkTree:
    def __init__(self, config, item, *, remote_path: Path | None = None, deadline=None):
        self.config = config
        self.item = item
        self.deadline = deadline if deadline is not None else time.monotonic() + 300
        key = item["source_key"]
        if not KEY.fullmatch(key) or not repository_ok(item["repository"]):
            raise GitError("The work tree source key or repository is invalid.")
        if item["kind"] not in ("PR", "ISSUE") or type(item["number"]) is not int or item["number"] < 1:
            raise GitError("The work tree item is invalid.")
        self.remote = str(remote_path.resolve()) if remote_path is not None else f"https://github.com/{item['repository']}.git"
        root = config.data_dir / "work"
        source = root / key
        # Source keys are unique per project. Keep a stable directory even if
        # a second project later adds a source with the same key.
        alternate = root / f".source-{item['source_id']}"
        marker = source / "source-id"
        if alternate.exists() or marker.exists() and marker.read_text() != str(item["source_id"]):
            source = alternate
        self.source = source
        self.clone = source / "clone"
        self.path = source / "trees" / f"{item['kind'].lower()}-{item['number']}"
        if chat_action_id := item.get("chat_action_id"):
            self.path = self.path.with_name(f"{self.path.name}-chat-{chat_action_id}")

    def seconds_left(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitError("The work action timed out.")
        return max(1, math.ceil(remaining))

    def _run(self, *args, cwd=None, auth=None, data=None, statuses=(0,), overrides=None, hooks=None):
        env = clean_environment()
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                   GIT_ASKPASS="/bin/false", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
        if cwd is None:
            env.update(GIT_DIR=str(self._linked_git_dir()), GIT_WORK_TREE=str(self.path.resolve()))
        cmd = ["git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
               "-c", "http.sslVerify=true", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
               "-c", "push.followTags=false", "-c", "push.recurseSubmodules=no"]
        if hooks is not None:
            cmd += ["-c", f"core.hooksPath={hooks}"]
        if self.remote.startswith("/"):
            cmd += ["-c", "protocol.file.allow=always"]
        elif auth:
            path = self.config.data_dir / "secrets" / auth
            if path.is_file():
                env["PMD_GIT_CREDENTIAL_FILE"] = str(path.resolve())
                helper = ('!f() { if test "$1" = get; then '
                          'printf "username=x-access-token\\npassword=%s\\n" "$(cat "$PMD_GIT_CREDENTIAL_FILE")"; fi; }; f')
                cmd += ["-c", f"credential.https://github.com.helper={helper}"]
        if overrides:
            env.update(overrides)
        try:
            result = subprocess.run([*cmd, *args], cwd=cwd or self.path, env=env, input=data,
                                    capture_output=True, timeout=self.seconds_left(), check=False)
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} timed out.") from None
        except OSError:
            raise GitError(f"git {args[0]} could not start.") from None
        if result.returncode not in statuses:
            # Git and remote stderr can contain arbitrary text. Never record it.
            if args[0] == "push" and re.search(rb"GH006|GH013|protected branch", result.stderr, re.I):
                raise BranchRefused("GitHub refused the branch update.")
            raise GitError(f"git {args[0]} failed (exit {result.returncode}).")
        return result

    def _linked_git_dir(self):
        link = self.path / ".git"
        try:
            if link.is_symlink() or not link.is_file():
                raise ValueError
            pointer = link.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir: "):
                raise ValueError
            target = pointer.removeprefix("gitdir: ")
            git_dir = (self.path / target).resolve()
            if git_dir.parent != (self.clone / ".git" / "worktrees").resolve():
                raise ValueError
            backlink = Path((git_dir / "gitdir").read_text(encoding="utf-8").strip()).resolve()
            if backlink != link.resolve():
                raise ValueError
        except (OSError, ValueError):
            raise BranchRefused("The work tree is no longer linked to the agent's source clone.") from None
        return git_dir

    def _ref(self, branch):
        ref = f"refs/heads/{branch}"
        if not branch or branch.startswith("-"):
            raise BranchRefused("The branch name is invalid.")
        self._run("check-ref-format", ref, cwd=self.clone)
        return ref

    def _verify_remote(self):
        for flags in ((), ("--push",)):
            url = self._run("remote", "get-url", *flags, "--all", "origin", cwd=self.clone).stdout
            if url.decode().splitlines() != [self.remote]:
                raise BranchRefused("The clone's origin does not match its source.")

    def prepare(self):
        sha = self.item["head_sha"]
        if not SHA.fullmatch(sha):
            raise GitError("The PR head commit is missing or invalid.")
        self._fetch()
        if self._tracking(self.item["head"]) != sha:
            raise HeadMoved("The remote PR head moved before the action started.")
        self._checkout(sha)

    def prepare_issue(self, base):
        self._fetch()
        self.item["base"] = base
        sha = self.base_sha()
        self.item["head_sha"] = sha
        self._checkout(sha)
        return sha

    def _fetch(self):
        self.source.mkdir(parents=True, exist_ok=True, mode=0o700)
        (self.source / "source-id").write_text(str(self.item["source_id"]), encoding="utf-8")
        if not self.clone.exists():
            self._run("clone", "--template=", "--no-local", "--no-checkout", "--", self.remote, str(self.clone),
                      cwd=self.source, auth="github-token")
        self._verify_remote()
        self._run("fetch", "--no-tags", "--prune", "origin", cwd=self.clone, auth="github-token")

    def _checkout(self, sha):
        self.remove()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._run("worktree", "add", "--detach", "--no-checkout", str(self.path), sha, cwd=self.clone)
        names = set(self._paths("ls-tree", "-r", "-z", "--name-only", sha))
        names.update(self._paths("ls-tree", "-r", "-z", "--name-only", self.base_sha()))
        if any(name == ".pmd-input" or name.startswith(".pmd-input/") for name in names):
            raise BranchRefused("The repository already tracks a path reserved for PMD inputs.")
        # Sparse-checkout patterns use gitignore syntax. Escape path metacharacters
        # in exact paths for tracked files that match the secret-name pattern.
        excluded = bytearray(SPARSE)
        for name in sorted(names):
            if SECRET_NAME.search(Path(name).name):
                if "\n" in name or "\r" in name:
                    raise BranchRefused("A secret-pattern path cannot safely be excluded.")
                escaped = re.sub(r"([\\*?\[\] ])", r"\\\1", name)
                excluded.extend(os.fsencode(f"!/{escaped}\n"))
        self._run("sparse-checkout", "set", "--no-cone", "--stdin", data=bytes(excluded))
        self._run("read-tree", "-m", "-u", "HEAD")
        exclude = self._linked_git_dir() / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("/.pmd-input/\n", encoding="utf-8")
        self._run("config", "--worktree", "core.excludesFile", str(exclude))

    def _tracking(self, branch):
        self._ref(branch)
        return self._run("rev-parse", "--verify", f"refs/remotes/origin/{branch}^{{commit}}",
                         cwd=self.clone).stdout.decode().strip()

    def base_sha(self):
        return self._tracking(self.item["base"])

    def _paths(self, *args):
        return [os.fsdecode(path) for path in self._run(*args).stdout.split(b"\0") if path]

    def visible_files(self):
        return [entry[2:] for entry in self._paths("ls-files", "-t", "-z") if entry.startswith("H ")]

    def pr_files(self):
        base = self._run("merge-base", self.item["head_sha"], self.base_sha()).stdout.decode().strip()
        return set(self._paths("diff", "--no-renames", "--name-only", "-z", base, self.item["head_sha"], "--"))

    def pr_diff(self):
        patch = self._run("diff", "--no-ext-diff", "--no-textconv", f"{self.base_sha()}...{self.item['head_sha']}", "--").stdout
        return patch[:120_000].decode("utf-8", "replace")

    def history(self, start, end):
        return self._run("log", "-40", "--format=%h %s", f"{start}..{end}", "--").stdout.decode("utf-8", "replace")

    def merge(self):
        base = self.base_sha()
        head = self.item["head_sha"]
        # The command does not commit, but Git still needs an identity to merge.
        identity = self._identity()
        result = self._run("merge", "--no-edit", "--no-commit", "--no-ff", base, statuses=(0, 1), overrides=identity)
        conflicts = self.conflicts()
        if result.returncode and not conflicts:
            raise GitError("Git could not start the conflict merge.")
        return conflicts, {"pr_commits": self.history(base, head), "base_commits": self.history(head, base)}

    def conflicts(self):
        return set(self._paths("diff", "--name-only", "-z", "--diff-filter=U", "--"))

    def merge_parent(self, end=None):
        if end is None and not (self._linked_git_dir() / "MERGE_HEAD").is_file():
            return None
        ref = f"{end}^2" if end else "MERGE_HEAD"
        result = self._run("rev-parse", "--verify", "--quiet", ref, statuses=(0, 1))
        return result.stdout.decode().strip() if result.returncode == 0 else None

    def first_parent(self, end):
        return self._run("rev-parse", "--verify", f"{end}^1").stdout.decode().strip()

    def changed_paths(self, start=None):
        start = self.item["head_sha"] if start is None else start
        return set(self._paths("diff", "--no-renames", "--name-only", "-z", start, "--")
                   + self._paths("diff", "--cached", "--no-renames", "--name-only", "-z", start, "--")
                   + self._paths("ls-files", "--others", "--exclude-standard", "-z"))

    def markers(self, paths):
        marker = re.compile(rb"^(<{7}|={7}|>{7})")
        found = []
        for name in sorted(set(self._paths("ls-files", "-z")) | paths):
            path = self.path / name
            if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(self.path.resolve()):
                with path.open("rb") as stream:
                    if any(marker.match(line) for line in stream):
                        found.append(name)
        return found

    def merge_entries(self):
        return set(self._paths("ls-files", "--stage", "-z"))

    def unmodified_merge_paths(self, entries):
        return {entry.split("\t", 1)[1] for entry in entries & self.merge_entries()
                if entry.split("\t", 1)[0].endswith(" 0")}

    def stage(self):
        self._run("add", "-A", "--sparse", "--", ".")

    def staged_paths(self):
        return set(self._paths("diff", "--cached", "--no-renames", "--name-only", "-z", self.item["head_sha"], "--"))

    def diff_changes(self, start, end=None):
        revision = [start, end] if end else ["--cached", start]
        changes = {}
        for line in self._paths("diff", "--numstat", "--no-renames", "-z", *revision, "--"):
            added, removed, path = line.split("\t", 2)
            changes[path] = None if added == "-" or removed == "-" else int(added) + int(removed)
        return changes

    def diff(self, end=None):
        start = self.item["head_sha"]
        revision = [start, end] if end else ["--cached", start]
        changes = self.diff_changes(start, end)
        patch = self._run("diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", *revision, "--").stdout
        return changes, patch

    def credential_diff(self, end=None, paths=None):
        if paths is not None and not paths:
            return b""
        pathspecs = [] if paths is None else [f":(literal){path}" for path in sorted(paths)]
        revision = [self.item["head_sha"], end] if end else ["--cached", self.item["head_sha"]]
        return self._run("diff", "--text", "--no-ext-diff", "--no-textconv", "--no-renames",
                         "--src-prefix=a/", "--dst-prefix=b/", "--unified=0", *revision, "--", *pathspecs).stdout

    def _identity(self):
        name, email = self.config.git_name.strip(), self.config.git_email.strip()
        if not name or not email or any(char in name + email for char in "\r\n<>\0"):
            raise GitError("Set git_name and git_email before the work agent can commit.")
        return dict(GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email, GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)

    def commit(self, action_id, summary, urls):
        message = [summary.strip(), "", f"PMD-Agent: {action_id}"]
        message.extend(f"Answers: {url}" for url in dict.fromkeys(urls) if url and "\n" not in url and "\r" not in url)
        self._run("commit", "--no-gpg-sign", "--file=-", data=("\n".join(message) + "\n").encode(),
                  overrides=self._identity())
        return self.head()

    def head(self):
        return self._run("rev-parse", "--verify", "HEAD").stdout.decode().strip()

    def remote_head(self, branch=None):
        ref = self._ref(branch or self.item["head"])
        self._verify_remote()
        result = self._run("ls-remote", "--refs", "origin", ref, cwd=self.clone, auth="github-token")
        for line in result.stdout.decode().splitlines():
            sha, name = line.split("\t", 1)
            if name == ref and SHA.fullmatch(sha):
                return sha
        return ""

    def push_issue(self, conn, gh, action, *, approval_id=None, on_delivery=None):
        item = write_item(conn, self.item["id"])
        branch, base, sha = self.item["head"], self.item["base"], action["prepared_sha"]
        prefix = item["branch_prefix"]
        ref = self._ref(branch)
        plan_approval = conn.execute("""
            SELECT a.choice FROM agent_action ac JOIN escalation e ON e.id = ac.answers_escalation_id
            JOIN escalation_answer a ON a.escalation_id = e.id
            WHERE ac.id = ? AND ac.work_item_id = ? AND ac.kind = 'WORK_ISSUE' AND ac.result = 'PREPARED'
              AND ac.branch = ? AND ac.start_sha = ? AND ac.prepared_sha = ? AND ac.check_result LIKE 'PASSED%'
              AND e.work_item_id = ac.work_item_id AND e.kind = 'PLAN' AND e.state = 'ANSWERED'
        """, (action["id"], item["id"], branch, self.item["head_sha"], sha)).fetchone()
        if (item["kind"] != "ISSUE" or item["repository"] != self.item["repository"] or not plan_approval
                or work.answer_choice("PLAN", plan_approval["choice"]) not in {"approve", "change the plan"}
                or not prefix or not branch.startswith(f"{prefix}{item['number']}-")
                or branch == base or gh.json(f"/repos/{item['repository']}").get("default_branch") != base):
            raise BranchRefused("The issue branch is outside the approved source and default branch.")
        if (not SHA.fullmatch(sha) or self.head() != sha or not action["check_result"].startswith("PASSED")
                or self._run("rev-parse", "HEAD^").stdout.decode().strip() != action["start_sha"]):
            raise BranchRefused("The issue work tree does not hold the checked commit.")
        if on_delivery:
            on_delivery()
        remote = self.remote_head()
        if remote == sha:
            return
        if remote or self.remote_head(base) != action["start_sha"]:
            raise HeadMoved("The issue branch already exists or the default branch moved before delivery.")
        item = write_item(conn, item["id"])
        if not branch.startswith(f"{item['branch_prefix']}{item['number']}-"):
            raise BranchRefused("The issue branch prefix changed before delivery.")
        if item["mode"] == "ASK" and not conn.execute("""
            SELECT 1 FROM escalation e JOIN escalation_answer a ON a.escalation_id = e.id
            WHERE e.id = ? AND e.action_id = ? AND e.state = 'OPEN' AND e.kind = 'APPROVE_PUSH' AND lower(a.choice) = 'push'
        """, (approval_id, action["id"])).fetchone():
            raise WriteRefused("The checked commit needs the owner's approval in ASK mode.")
        if not write_token_available(self.config.data_dir):
            raise WriteRefused("GitHub write token is unavailable.")
        # Git calls this hook with the remote advertisement it will use. Require
        # an absent ref there as well as in ls-remote, including during a race.
        hooks = self.source / "issue-push-hooks"
        hooks.mkdir(mode=0o700, exist_ok=True)
        hook = hooks / "pre-push"
        hook.write_text('#!/bin/sh\nwhile read -r local_ref local_sha remote_ref remote_sha; do\n'
                        '    case "$remote_sha" in *[!0]*) exit 1 ;; esac\ndone\n', encoding="utf-8")
        hook.chmod(0o700)
        status = None
        try:
            self._run("push", "origin", f"HEAD:{ref}", auth="github-write-token", hooks=hooks)
            status = 0
        finally:
            work.log_request(conn, action_id=action["id"], method="PUSH", host="github.com",
                             path=f"/{item['repository']}/{ref}", status=status)

    def push(self, conn, gh, action_id, start_sha, prepared_sha, *, authorize, approval_id=None):
        item = write_item(conn, self.item["id"])
        if item["kind"] != "PR" or any(item[field] != self.item[field] for field in ("repository", "head", "base")):
            raise BranchRefused("Only the head branch of the owner's current PR may be pushed.")
        action = conn.execute("""
            SELECT 1 FROM agent_action WHERE id = ? AND work_item_id = ? AND branch = ?
              AND start_sha = ? AND prepared_sha = ? AND check_result LIKE 'PASSED%'
        """, (action_id, item["id"], item["head"], start_sha, prepared_sha)).fetchone()
        if not action or start_sha == prepared_sha:
            raise BranchRefused("Only a recorded, checked commit may be pushed.")
        repo = item["repository"]
        ref = self._ref(item["head"])
        metadata = gh.json(f"/repos/{repo}")
        branch = gh.json(f"/repos/{repo}/branches/{quote(item['head'], safe='')}")
        pr = gh.json(f"/repos/{repo}/pulls/{item['number']}")
        owners, _ = work.owner_logins(conn, item["project_id"])
        if (not metadata.get("default_branch") or item["head"] == metadata["default_branch"]
                or branch.get("name") != item["head"] or branch.get("protected") is not False
                or pr.get("number") != item["number"] or pr.get("state") != "open"
                or login(pr.get("user")) not in owners or not pull_repository(pr, repo)
                or (pr.get("head") or {}).get("ref") != item["head"]
                or (pr.get("base") or {}).get("ref") != item["base"]):
            raise BranchRefused("GitHub did not confirm an eligible, unprotected PR branch.")
        if (pr.get("head") or {}).get("sha") != start_sha or self.remote_head() != start_sha:
            raise HeadMoved("The remote PR head moved before the push.")
        if not SHA.fullmatch(prepared_sha) or self.head() != prepared_sha:
            raise BranchRefused("The work tree no longer holds the checked commit.")
        self._run("merge-base", "--is-ancestor", start_sha, prepared_sha)
        if not write_token_available(self.config.data_dir):
            raise WriteRefused("GitHub write token is unavailable.")
        authorize()
        if write_item(conn, item["id"])["mode"] == "ASK" and not conn.execute("""
            SELECT 1 FROM escalation e JOIN escalation_answer a ON a.escalation_id = e.id
            WHERE e.id = ? AND e.action_id = ? AND e.state = 'OPEN' AND
              (e.kind = 'APPROVE_PUSH' AND lower(trim(a.choice)) = 'push' OR
               e.kind = 'RULE' AND e.rule = 'R-W6 case 3' AND replace(lower(trim(a.choice)), '_', ' ') = 'go ahead')
        """, (approval_id, action_id)).fetchone():
            raise WriteRefused("The checked commit needs the owner's approval in ASK mode.")
        status = None
        try:
            self._run("push", "origin", f"HEAD:{ref}", auth="github-write-token")
            status = 0
        except GitError:
            head = self.remote_head()
            if head not in (start_sha, prepared_sha):
                raise HeadMoved("The remote PR head moved during the push.") from None
            if head == prepared_sha:
                status = 0
            else:
                raise
        finally:
            work.log_request(conn, action_id=action_id, method="PUSH", host="github.com", path=f"/{repo}/{ref}",
                             status=status)

    def remove(self):
        if self.path.exists() and self.clone.is_dir():
            self._run("worktree", "remove", "--force", str(self.path), cwd=self.clone)
