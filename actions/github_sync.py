"""Host + Server + GitHub repository synchronizer for Orion."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from config import (
    get_git_sync_local_root,
    get_git_sync_owner,
    get_git_sync_repos,
    get_git_sync_server_root,
    get_git_sync_server_ssh,
    get_git_sync_ssh_timeout,
)

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_SSH_TARGET_RE = re.compile(r"^(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9.-]+$")
_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]+$")

_SECRET_EXACT_NAMES = frozenset({
    ".env",
    "api_keys.json",
    "credentials.json",
    "google_token.json",
    ".npmrc",
    ".pypirc",
    "id_rsa",
    "id_ed25519",
})
_SECRET_SUBSTRINGS = ("secret", "credential", "token", "service_account")
_SECRET_EXTENSIONS = (".pem", ".key", ".p12", ".pfx", ".sqlite", ".db")

_LOCAL_CHANGE_STATES = frozenset({
    "AHEAD_CLEAN",
    "DIRTY_ONLY",
    "AHEAD_AND_DIRTY",
    "BEHIND_DIRTY",
    "DIVERGED",
    "NO_UPSTREAM",
})

_NON_INTERACTIVE_GIT_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=5",
}


def _validate_repo_name(name: str) -> str:
    cleaned = str(name or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or cleaned.startswith("-")
        or "/" in cleaned
        or "\\" in cleaned
        or not _REPO_NAME_RE.match(cleaned)
    ):
        raise ValueError(f"Invalid repository name: {name!r}")
    return cleaned


def _resolve_local_repo_path(local_root: Path, repo_name: str) -> Path:
    safe_name = _validate_repo_name(repo_name)
    root_resolved = local_root.resolve()
    candidate = (root_resolved / safe_name).resolve()
    if candidate.parent != root_resolved:
        raise ValueError(f"Repository path escapes local root: {repo_name!r}")
    return candidate


def _validate_ssh_target(ssh_target: str) -> str:
    cleaned = str(ssh_target or "").strip()
    if not cleaned or cleaned.startswith("-") or not _SSH_TARGET_RE.match(cleaned):
        raise ValueError(f"Invalid SSH target: {ssh_target!r}")
    return cleaned


def _validate_remote_root(remote_root: str) -> str:
    cleaned = str(remote_root or "").strip()
    if not cleaned or cleaned.startswith("-") or "\n" in cleaned or "\r" in cleaned:
        raise ValueError(f"Invalid remote root: {remote_root!r}")
    return cleaned


def _remote_repo_expr(remote_root: str, repo_name: str) -> str:
    """Return a shell-safe remote path expression allowing leading ~/ expansion."""
    root = _validate_remote_root(remote_root).rstrip("/")
    safe_repo = _validate_repo_name(repo_name)
    if root == "~":
        return f"~/{shlex.quote(safe_repo)}"
    if root.startswith("~/"):
        rel = root[2:]
        return f"~/{shlex.quote(f'{rel}/{safe_repo}')}"
    return shlex.quote(f"{root}/{safe_repo}")


def _is_secret_candidate(path_str: str) -> bool:
    name = Path(path_str).name.lower()
    if name in _SECRET_EXACT_NAMES or name.startswith(".env."):
        return True
    if any(sub in name for sub in _SECRET_SUBSTRINGS):
        return True
    if any(name.endswith(ext) for ext in _SECRET_EXTENSIONS):
        return True
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    return False


def _run_local_git(repo_path: Path, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_path), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_NON_INTERACTIVE_GIT_ENV,
    )


def _run_remote_cmd(
    ssh_target: str,
    remote_cmd: str,
    connect_timeout: int = 3,
    timeout: int = 20,
) -> subprocess.CompletedProcess:
    target = _validate_ssh_target(ssh_target)
    return subprocess.run(
        [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={connect_timeout}",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=1",
            "--",
            target,
            remote_cmd,
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_NON_INTERACTIVE_GIT_ENV,
    )


def _probe_server_online(ssh_target: str, connect_timeout: int = 3) -> bool:
    if not str(ssh_target or "").strip():
        return False
    try:
        res = _run_remote_cmd(
            ssh_target,
            "true",
            connect_timeout=connect_timeout,
            timeout=connect_timeout + 3,
        )
        return res.returncode == 0
    except Exception:
        return False


def _extract_github_owner(remote_url: str) -> str:
    url = (remote_url or "").strip()
    m = re.search(r"github\.com[:/]([^/]+)/[^/]+?(?:\.git)?$", url, re.IGNORECASE)
    return m.group(1).lower() if m else ""


def discover_repos(
    local_root: Path,
    *,
    repo: str = "",
    include_all: bool = False,
    owner: str | None = None,
    allowlist: list[str] | None = None,
) -> list[str]:
    """Discover target Git repository folder names under local_root."""
    if not local_root.exists() or not local_root.is_dir():
        return []

    if repo:
        candidate = _resolve_local_repo_path(local_root, repo)
        if candidate.is_dir() and (candidate / ".git").exists():
            return [candidate.name]
        return []

    configured = allowlist if allowlist is not None else get_git_sync_repos()
    if configured:
        selected: list[str] = []
        for item in configured:
            try:
                candidate = _resolve_local_repo_path(local_root, item)
            except ValueError:
                continue
            if candidate.is_dir() and (candidate / ".git").exists():
                selected.append(candidate.name)
        return sorted(dict.fromkeys(selected), key=str.lower)

    target_owner = (owner if owner is not None else get_git_sync_owner()).strip().lower()
    repos: list[str] = []
    for entry in sorted(local_root.iterdir(), key=lambda p: p.name.lower()):
        if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
            continue
        if not (entry / ".git").exists():
            continue
        try:
            _resolve_local_repo_path(local_root, entry.name)
        except ValueError:
            continue
        if include_all or not target_owner:
            repos.append(entry.name)
            continue
        try:
            res = _run_local_git(entry, ["remote", "get-url", "origin"], timeout=5)
            if res.returncode == 0 and _extract_github_owner(res.stdout) == target_owner:
                repos.append(entry.name)
        except Exception:
            continue
    return repos


@dataclass
class SideStatus:
    """Normalized Git state for one repository on either Host or Server."""

    side: str
    state: str
    branch: str = ""
    head_sha: str = ""
    upstream: str = ""
    ahead: int = 0
    behind: int = 0
    staged_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    secret_files: list[str] = field(default_factory=list)
    unpushed_commits: list[str] = field(default_factory=list)
    diff_stat: str = ""
    detail: str = ""

    @property
    def is_dirty(self) -> bool:
        return bool(self.staged_files or self.modified_files or self.untracked_files)

    @property
    def has_local_changes(self) -> bool:
        return self.state in _LOCAL_CHANGE_STATES


def _is_ignored_untracked(path_str: str) -> bool:
    """Return True for local-only untracked artifacts (.claudedocs, pycache, .lock)."""
    norm = path_str.replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = norm.split("/")
    if ".claudedocs" in parts or "__pycache__" in parts:
        return True
    lower = norm.lower()
    return lower.endswith(".pyc") or lower.endswith(".pyo") or lower.endswith(".lock")


def _parse_porcelain_v2_z(raw_z: str) -> dict:
    """Parse `git status --porcelain=v2 --branch -z` output losslessly."""
    branch = ""
    head_sha = ""
    upstream = ""
    ahead = 0
    behind = 0
    staged: list[str] = []
    modified: list[str] = []
    untracked: list[str] = []
    unmerged: list[str] = []

    tokens = raw_z.split("\0")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if tok.startswith("# branch.oid "):
            head_sha = tok.split(" ", 2)[2].strip()
        elif tok.startswith("# branch.head "):
            branch = tok.split(" ", 2)[2].strip()
        elif tok.startswith("# branch.upstream "):
            upstream = tok.split(" ", 2)[2].strip()
        elif tok.startswith("# branch.ab "):
            m = re.search(r"\+(\d+)\s+-(\d+)", tok)
            if m:
                ahead = int(m.group(1))
                behind = int(m.group(2))
        elif tok.startswith("1 "):
            parts = tok.split(" ", 8)
            xy = parts[1] if len(parts) > 1 else ".."
            path = parts[8] if len(parts) > 8 else ""
            if path:
                if xy[0] != ".":
                    staged.append(path)
                if xy[1] != ".":
                    modified.append(path)
        elif tok.startswith("2 "):
            parts = tok.split(" ", 9)
            xy = parts[1] if len(parts) > 1 else ".."
            path = parts[9] if len(parts) > 9 else ""
            if i < len(tokens):
                i += 1  # consume origPath NUL token
            if path:
                if xy[0] != ".":
                    staged.append(path)
                if xy[1] != ".":
                    modified.append(path)
        elif tok.startswith("u "):
            parts = tok.split(" ", 10)
            path = parts[10] if len(parts) > 10 else ""
            if path:
                unmerged.append(path)
        elif tok.startswith("? "):
            path = tok[2:]
            if path and (not _is_ignored_untracked(path) or _is_secret_candidate(path)):
                untracked.append(path)

    return {
        "branch": branch,
        "head_sha": head_sha,
        "upstream": upstream,
        "ahead": ahead,
        "behind": behind,
        "staged": staged,
        "modified": modified,
        "untracked": untracked,
        "unmerged": unmerged,
    }


def _classify_side_state(parsed: dict, op_in_progress: bool) -> str:
    if op_in_progress or parsed["unmerged"] or parsed["branch"] == "(detached)":
        return "BLOCKED_OP"
    dirty = bool(parsed["staged"] or parsed["modified"] or parsed["untracked"])
    if not parsed["upstream"]:
        return "NO_UPSTREAM"
    ahead = parsed["ahead"]
    behind = parsed["behind"]
    if ahead > 0 and behind > 0:
        return "DIVERGED"
    if behind > 0:
        return "BEHIND_DIRTY" if dirty else "BEHIND_CLEAN"
    if ahead > 0:
        return "AHEAD_AND_DIRTY" if dirty else "AHEAD_CLEAN"
    return "DIRTY_ONLY" if dirty else "CLEAN_SYNCED"


def _has_local_git_op(repo_path: Path) -> bool:
    git_dir = repo_path / ".git"
    if not git_dir.is_dir():
        return False
    markers = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "REVERT_HEAD")
    return any((git_dir / m).exists() for m in markers)


def inspect_host_repo(local_root: Path, repo_name: str, *, fetch: bool = True) -> SideStatus:
    """Inspect a local repository on the host PC."""
    try:
        repo_path = _resolve_local_repo_path(local_root, repo_name)
    except ValueError as exc:
        return SideStatus(side="host", state="MISSING", detail=str(exc))

    if not repo_path.is_dir() or not (repo_path / ".git").exists():
        return SideStatus(side="host", state="MISSING", detail="Not cloned on host.")

    if fetch:
        try:
            f_res = _run_local_git(repo_path, ["fetch", "--prune", "origin"], timeout=20)
            if f_res.returncode != 0:
                msg = (f_res.stderr or f_res.stdout or "fetch failed").strip()[:160]
                return SideStatus(side="host", state="FETCH_FAILED", detail=msg)
        except Exception as exc:
            return SideStatus(side="host", state="FETCH_FAILED", detail=str(exc)[:160])

    st_res = _run_local_git(repo_path, ["status", "--porcelain=v2", "--branch", "-z"], timeout=10)
    if st_res.returncode != 0:
        return SideStatus(
            side="host",
            state="FETCH_FAILED",
            detail=(st_res.stderr or "git status failed").strip()[:160],
        )

    parsed = _parse_porcelain_v2_z(st_res.stdout)
    state = _classify_side_state(parsed, _has_local_git_op(repo_path))
    all_dirty = parsed["staged"] + parsed["modified"] + parsed["untracked"]
    secrets = sorted({p for p in all_dirty if _is_secret_candidate(p)})

    unpushed: list[str] = []
    diff_stat = ""
    if state in ("AHEAD_CLEAN", "AHEAD_AND_DIRTY", "DIVERGED", "NO_UPSTREAM"):
        log_range = "@{u}..HEAD" if parsed["upstream"] else "HEAD"
        lg = _run_local_git(repo_path, ["log", "--oneline", "-n", "10", log_range], timeout=10)
        if lg.returncode == 0:
            unpushed = [line.strip() for line in lg.stdout.splitlines() if line.strip()]
        if parsed["upstream"]:
            ds = _run_local_git(repo_path, ["diff", "--stat", "@{u}..HEAD"], timeout=10)
            if ds.returncode == 0:
                diff_stat = ds.stdout.strip()[:300]

    return SideStatus(
        side="host",
        state=state,
        branch=parsed["branch"],
        head_sha=parsed["head_sha"],
        upstream=parsed["upstream"],
        ahead=parsed["ahead"],
        behind=parsed["behind"],
        staged_files=parsed["staged"],
        modified_files=parsed["modified"],
        untracked_files=parsed["untracked"],
        secret_files=secrets,
        unpushed_commits=unpushed,
        diff_stat=diff_stat,
    )


def _parse_server_bundle(raw_stdout: str) -> tuple[str, bool, str, list[str], str]:
    """Parse single-SSH-call sentinel output from inspect_server_repo."""
    lines = raw_stdout.splitlines()
    if "__GS_MISSING__" in lines:
        return ("MISSING", False, "", [], "")
    for idx, line in enumerate(lines):
        if line == "__GS_FETCH_FAIL__":
            detail = "\n".join(lines[idx + 1 :]).strip()[:160] or "remote fetch failed"
            return ("FETCH_FAILED", False, "", [], detail)

    op_in_progress = "__GS_OP__" in lines
    status_b64 = ""
    log_lines: list[str] = []
    section = ""
    for line in lines:
        if line == "__GS_STATUS_B64__":
            section = "status"
            continue
        if line == "__GS_LOG__":
            section = "log"
            continue
        if line.startswith("__GS_"):
            section = ""
            continue
        if section == "status":
            status_b64 += line.strip()
        elif section == "log" and line.strip():
            log_lines.append(line.strip())

    raw_status = ""
    if status_b64:
        try:
            raw_status = base64.b64decode(status_b64).decode("utf-8", errors="replace")
        except Exception:
            return ("FETCH_FAILED", op_in_progress, "", [], "invalid remote status encoding")
    return ("OK", op_in_progress, raw_status, log_lines[:10], "")


def inspect_server_repo(
    ssh_target: str,
    remote_root: str,
    repo_name: str,
    *,
    fetch: bool = True,
    connect_timeout: int = 3,
) -> SideStatus:
    """Inspect a repository on the remote server in a single non-interactive SSH call."""
    try:
        repo_expr = _remote_repo_expr(remote_root, repo_name)
    except ValueError as exc:
        return SideStatus(side="server", state="MISSING", detail=str(exc))

    fetch_block = (
        f"if ! GIT_TERMINAL_PROMPT=0 git -C {repo_expr} fetch --prune origin 2>&1; then "
        f"echo '__GS_FETCH_FAIL__'; exit 0; fi; "
        if fetch
        else ""
    )
    remote_script = (
        f"if [ ! -d {repo_expr}/.git ]; then echo '__GS_MISSING__'; exit 0; fi; "
        f"{fetch_block}"
        f"for m in MERGE_HEAD rebase-merge rebase-apply CHERRY_PICK_HEAD REVERT_HEAD; do "
        f"if [ -e {repo_expr}/.git/$m ]; then echo '__GS_OP__'; break; fi; done; "
        f"echo '__GS_STATUS_B64__'; "
        f"GIT_TERMINAL_PROMPT=0 git -C {repo_expr} status --porcelain=v2 --branch -z | base64 | tr -d '\\n'; echo ''; "
        f"echo '__GS_LOG__'; "
        f"GIT_TERMINAL_PROMPT=0 git -C {repo_expr} log --oneline -n 10 @{{u}}..HEAD 2>/dev/null || "
        f"GIT_TERMINAL_PROMPT=0 git -C {repo_expr} log --oneline -n 10 HEAD 2>/dev/null || true"
    )

    try:
        res = _run_remote_cmd(ssh_target, remote_script, connect_timeout=connect_timeout, timeout=25)
    except Exception as exc:
        return SideStatus(side="server", state="OFFLINE", detail=str(exc)[:160])

    if res.returncode == 255:
        return SideStatus(side="server", state="OFFLINE", detail="SSH unreachable.")
    if res.returncode != 0 and not res.stdout.strip():
        return SideStatus(side="server", state="FETCH_FAILED", detail=(res.stderr or "remote inspect failed").strip()[:160])

    kind, op_in_progress, raw_status, log_lines, detail = _parse_server_bundle(res.stdout)
    if kind == "MISSING":
        return SideStatus(side="server", state="MISSING", detail="Not cloned on server.")
    if kind == "FETCH_FAILED":
        return SideStatus(side="server", state="FETCH_FAILED", detail=detail)

    parsed = _parse_porcelain_v2_z(raw_status)
    state = _classify_side_state(parsed, op_in_progress)
    all_dirty = parsed["staged"] + parsed["modified"] + parsed["untracked"]
    secrets = sorted({p for p in all_dirty if _is_secret_candidate(p)})

    unpushed = (
        log_lines
        if state in ("AHEAD_CLEAN", "AHEAD_AND_DIRTY", "DIVERGED", "NO_UPSTREAM")
        else []
    )

    return SideStatus(
        side="server",
        state=state,
        branch=parsed["branch"],
        head_sha=parsed["head_sha"],
        upstream=parsed["upstream"],
        ahead=parsed["ahead"],
        behind=parsed["behind"],
        staged_files=parsed["staged"],
        modified_files=parsed["modified"],
        untracked_files=parsed["untracked"],
        secret_files=secrets,
        unpushed_commits=unpushed,
        diff_stat="",
    )


@dataclass
class PendingGitPush:
    token: str
    plan_hash: str
    repo: str
    side: str
    branch: str
    needs_upstream: bool
    created_at: float


class GitPushConfirmationGate:
    """Two-step verbal confirmation gate for Git pushes with TOCTOU plan hashing."""

    def __init__(self, min_delay: float = 0.5, max_window: float = 120.0) -> None:
        self.min_delay = float(min_delay)
        self.max_window = float(max_window)
        self._lock = threading.Lock()
        self._pending: dict[str, PendingGitPush] = {}

    def register(self, pending: PendingGitPush) -> None:
        with self._lock:
            self._pending[pending.repo] = pending

    def get(self, repo: str = "", token: str = "") -> PendingGitPush | None:
        with self._lock:
            if repo and repo in self._pending:
                return self._pending[repo]
            if token:
                for item in self._pending.values():
                    if item.token == token:
                        return item
            if not repo and not token and len(self._pending) == 1:
                return next(iter(self._pending.values()))
            return None

    def pop(self, repo: str) -> None:
        with self._lock:
            self._pending.pop(repo, None)

    def clear(self) -> int:
        with self._lock:
            count = len(self._pending)
            self._pending.clear()
            return count


_PUSH_GATE = GitPushConfirmationGate()
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
_SERVER_REPO_SERVICES: dict[str, str] = {"anubis": "anubis.service"}


@dataclass
class PendingServerRestart:
    repo: str
    service: str
    created_at: float


class ServerRestartConfirmationGate:
    """Two-step verbal confirmation gate for restarting remote systemd services."""

    def __init__(self, min_delay: float = 0.5, max_window: float = 120.0) -> None:
        self.min_delay = float(min_delay)
        self.max_window = float(max_window)
        self._lock = threading.Lock()
        self._pending: dict[str, PendingServerRestart] = {}

    def register(self, pending: PendingServerRestart) -> None:
        with self._lock:
            self._pending[pending.repo.lower()] = pending

    def get(self, repo: str = "") -> PendingServerRestart | None:
        with self._lock:
            key = repo.lower().strip()
            if key and key in self._pending:
                return self._pending[key]
            if not key and len(self._pending) == 1:
                return next(iter(self._pending.values()))
            return None

    def pop(self, repo: str) -> None:
        with self._lock:
            self._pending.pop(repo.lower().strip(), None)

    def clear(self) -> int:
        with self._lock:
            count = len(self._pending)
            self._pending.clear()
            return count


_RESTART_GATE = ServerRestartConfirmationGate()


def _restart_server_service(ssh_target: str, service: str, connect_timeout: int = 3) -> tuple[bool, str]:
    svc = str(service or "").strip()
    if not _SERVICE_NAME_RE.match(svc):
        return False, f"Invalid service name: {service!r}"
    cmd = f"systemctl --user restart {shlex.quote(svc)} && systemctl --user is-active {shlex.quote(svc)}"
    res = _run_remote_cmd(ssh_target, cmd, connect_timeout=connect_timeout, timeout=20)
    if res.returncode == 0:
        return True, f"Restarted {svc} on Server (active)."
    detail = (res.stderr or res.stdout or "service restart failed").strip()[:160]
    return False, detail


def _queue_server_restart_prompt(repo_name: str) -> str:
    service = _SERVER_REPO_SERVICES.get(repo_name.lower().strip())
    if not service:
        return ""
    _RESTART_GATE.register(
        PendingServerRestart(repo=repo_name, service=service, created_at=time.monotonic())
    )
    return (
        f" Would you like me to restart {service} on the server? "
        f"Ask the user and call github_sync(action='restart_service', repo='{repo_name}', confirmed=true) only if they say yes."
    )


def cancel_pending_git_confirmations() -> str:
    """Cancel all pending Git push and server restart confirmations."""
    push_count = _PUSH_GATE.clear()
    restart_count = _RESTART_GATE.clear()
    total = push_count + restart_count
    if total:
        return f"Cancelled {total} pending Git sync confirmation(s)."
    return "No pending Git push confirmations."


def _same_clean_commit(host: SideStatus, server: SideStatus) -> bool:
    return (
        host.state == "AHEAD_CLEAN"
        and server.state == "AHEAD_CLEAN"
        and bool(host.branch)
        and host.branch == server.branch
        and bool(host.head_sha)
        and host.head_sha == server.head_sha
    )


def _compute_plan_hash(
    repo: str,
    push_side: str,
    branch: str,
    host: SideStatus,
    server_online: bool,
    server: SideStatus,
    commits: list[str],
) -> str:
    payload = "|".join([
        repo,
        push_side,
        branch,
        host.state,
        host.head_sha,
        ",".join(sorted(host.staged_files + host.modified_files + host.untracked_files)),
        "1" if server_online else "0",
        server.state,
        server.head_sha,
        ",".join(sorted(server.staged_files + server.modified_files + server.untracked_files)),
        ";".join(commits),
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _format_branch_label(branch: str) -> str:
    if branch == "main":
        return "main"
    return f"{branch or 'unknown'} (non-main)"


def _format_side_changes(status: SideStatus) -> str:
    parts: list[str] = []
    if status.unpushed_commits:
        parts.append(f"{len(status.unpushed_commits)} unpushed commit(s): " + "; ".join(status.unpushed_commits[:3]))
    dirty = status.staged_files + status.modified_files + status.untracked_files
    if dirty:
        parts.append(f"{len(dirty)} uncommitted file(s): {', '.join(dirty[:5])}")
    if status.secret_files:
        parts.append(f"SENSITIVE FILES DETECTED (never stage/push): {', '.join(status.secret_files[:4])}")
    return " | ".join(parts) or status.state


def _pull_ff_only_host(local_root: Path, repo_name: str) -> tuple[bool, str]:
    repo_path = _resolve_local_repo_path(local_root, repo_name)
    res = _run_local_git(repo_path, ["pull", "--ff-only"], timeout=25)
    if res.returncode == 0:
        return True, (res.stdout or "Updated.").strip()[:120]
    return False, (res.stderr or res.stdout or "pull failed").strip()[:160]


def _pull_ff_only_server(
    ssh_target: str,
    remote_root: str,
    repo_name: str,
    connect_timeout: int,
) -> tuple[bool, str]:
    repo_expr = _remote_repo_expr(remote_root, repo_name)
    cmd = f"GIT_TERMINAL_PROMPT=0 git -C {repo_expr} pull --ff-only"
    res = _run_remote_cmd(ssh_target, cmd, connect_timeout=connect_timeout, timeout=25)
    if res.returncode == 0:
        return True, (res.stdout or "Updated.").strip()[:120]
    return False, (res.stderr or res.stdout or "remote pull failed").strip()[:160]


def _push_side(
    *,
    side: str,
    local_root: Path,
    ssh_target: str,
    remote_root: str,
    repo_name: str,
    branch: str,
    needs_upstream: bool,
    connect_timeout: int,
) -> tuple[bool, str]:
    if not branch or branch == "(detached)" or not _BRANCH_NAME_RE.match(branch):
        return False, f"Refusing push for unsafe or detached branch: {branch!r}"
    refspec = f"HEAD:refs/heads/{branch}"
    if side == "host":
        repo_path = _resolve_local_repo_path(local_root, repo_name)
        args = ["push", "-u", "origin", "--", refspec] if needs_upstream else ["push", "origin", "--", refspec]
        res = _run_local_git(repo_path, args, timeout=30)
        if res.returncode == 0:
            return True, f"Pushed {repo_name} ({branch}) from Host PC."
        return False, (res.stderr or res.stdout or "push failed").strip()[:180]

    repo_expr = _remote_repo_expr(remote_root, repo_name)
    u_flag = "-u " if needs_upstream else ""
    cmd = f"GIT_TERMINAL_PROMPT=0 git -C {repo_expr} push {u_flag}origin -- {shlex.quote(refspec)}"
    res = _run_remote_cmd(ssh_target, cmd, connect_timeout=connect_timeout, timeout=30)
    if res.returncode == 0:
        return True, f"Pushed {repo_name} ({branch}) from Server."
    return False, (res.stderr or res.stdout or "remote push failed").strip()[:180]


def evaluate_repo(
    repo: str,
    host: SideStatus,
    server: SideStatus,
    server_online: bool,
) -> dict:
    """Evaluate combined Host + Server state for one repository."""
    if host.state in ("BLOCKED_OP", "FETCH_FAILED"):
        return {"outcome": "BLOCKED", "repo": repo, "reason": f"Host {host.state}: {host.detail}"}
    if server_online and server.state in ("BLOCKED_OP", "FETCH_FAILED"):
        return {"outcome": "BLOCKED", "repo": repo, "reason": f"Server {server.state}: {server.detail}"}
    if host.state in ("DIVERGED", "BEHIND_DIRTY"):
        return {"outcome": "BLOCKED", "repo": repo, "reason": f"Host {host.state} on {host.branch}; manual sync needed."}
    if server_online and server.state in ("DIVERGED", "BEHIND_DIRTY"):
        return {"outcome": "BLOCKED", "repo": repo, "reason": f"Server {server.state} on {server.branch}; manual sync needed."}

    if server_online and host.has_local_changes and server.has_local_changes and not _same_clean_commit(host, server):
        return {
            "outcome": "BLOCKED_BOTH_CHANGED",
            "repo": repo,
            "reason": (
                f"CONFLICT BLOCKED for {repo}: both Host PC (branch {_format_branch_label(host.branch)}: "
                f"{_format_side_changes(host)}) and Server (branch {_format_branch_label(server.branch)}: "
                f"{_format_side_changes(server)}) have different changes. "
                f"Push to main/remote is blocked; resolve and reconcile one side manually first."
            ),
        }

    if host.is_dirty and host.state in ("DIRTY_ONLY", "AHEAD_AND_DIRTY"):
        return {
            "outcome": "DIRTY_NEEDS_COMMIT",
            "repo": repo,
            "side": "host",
            "reason": (
                f"Host PC has uncommitted changes in {repo} on branch {_format_branch_label(host.branch)}: "
                f"{_format_side_changes(host)}. Commit manually before pushing."
            ),
        }
    if server_online and server.is_dirty and server.state in ("DIRTY_ONLY", "AHEAD_AND_DIRTY"):
        return {
            "outcome": "DIRTY_NEEDS_COMMIT",
            "repo": repo,
            "side": "server",
            "reason": (
                f"Server has uncommitted changes in {repo} on branch {_format_branch_label(server.branch)}: "
                f"{_format_side_changes(server)}. Commit manually before pushing."
            ),
        }

    push_side = ""
    push_status: SideStatus | None = None
    if host.state in ("AHEAD_CLEAN", "NO_UPSTREAM"):
        push_side = "host"
        push_status = host
    elif server_online and server.state in ("AHEAD_CLEAN", "NO_UPSTREAM"):
        push_side = "server"
        push_status = server

    if push_status is not None:
        other = server if push_side == "host" else host
        other_label = "Server" if push_side == "host" else "Host PC"
        notes: list[str] = []
        if not server_online:
            notes.append("Server is offline so server-side changes could not be checked.")
        elif other.state == "MISSING":
            notes.append(f"{other_label} does not have {repo} cloned.")
        elif other.branch and other.branch != push_status.branch:
            notes.append(f"{other_label} is on a different branch ({_format_branch_label(other.branch)}).")
        if _same_clean_commit(host, server):
            notes.append(f"Host PC and Server share identical commit {host.head_sha[:7]}.")
        if push_status.state == "NO_UPSTREAM":
            notes.append(f"Branch {push_status.branch} has no upstream yet (will push with -u).")

        plan_hash = _compute_plan_hash(
            repo,
            push_side,
            push_status.branch,
            host,
            server_online,
            server,
            push_status.unpushed_commits,
        )
        return {
            "outcome": "PUSH_PREVIEW_REQUIRED",
            "repo": repo,
            "push_side": push_side,
            "branch": push_status.branch,
            "needs_upstream": push_status.state == "NO_UPSTREAM",
            "commits": push_status.unpushed_commits,
            "diff_stat": push_status.diff_stat,
            "notes": notes,
            "plan_hash": plan_hash,
            "token": plan_hash[:12],
        }

    pull_host = host.state == "BEHIND_CLEAN"
    pull_server = server_online and server.state == "BEHIND_CLEAN"
    if pull_host or pull_server:
        return {
            "outcome": "PULL_FF_ONLY",
            "repo": repo,
            "pull_host": pull_host,
            "pull_server": pull_server,
        }

    return {"outcome": "UP_TO_DATE", "repo": repo}


def _build_halted_preview(ev: dict) -> str:
    side_name = "Host PC" if ev["push_side"] == "host" else "Server"
    branch_label = _format_branch_label(ev["branch"])
    commits_text = "; ".join(ev["commits"][:5]) if ev["commits"] else "unpushed commits"
    notes_text = (" Notes: " + " ".join(ev["notes"])) if ev["notes"] else ""
    return (
        f"HALTED: Ready to push {ev['repo']} from {side_name} to branch {branch_label}. "
        f"Changes: {commits_text}.{notes_text} "
        f"Tell the user the exact repo, branch ({branch_label}), and changes, ask for explicit confirmation, and STOP. "
        f"DO NOT pass confirmed=true until the user confirms in their next turn (token={ev['token']})."
    )


def _log_ui(player, text: str) -> None:
    if player and hasattr(player, "write_log"):
        try:
            player.write_log(text)
        except Exception:
            pass


def _join_bounded_items(items: list[str], max_chars: int = 320) -> str:
    """Join items at whole-item boundaries without mid-word truncation."""
    kept: list[str] = []
    total = 0
    for item in items:
        sep = 2 if kept else 0
        if total + sep + len(item) > max_chars:
            remaining = len(items) - len(kept)
            kept.append(f"+{remaining} more")
            break
        kept.append(item)
        total += sep + len(item)
    return ", ".join(kept)


def github_sync(
    parameters: dict | None = None,
    response=None,
    player=None,
    session_memory=None,
    speak=None,
) -> str:
    """Inspect, fast-forward sync, and safely push GitHub repositories across Host PC and Server."""
    del response, session_memory, speak
    params = dict(parameters or {})
    action = str(params.get("action") or "sync").strip().lower()
    repo_arg = str(params.get("repo") or "").strip()
    include_all = bool(params.get("include_all", False))
    confirmed = params.get("confirmed") is True or str(params.get("confirmed", "")).lower() in ("true", "yes", "1")
    token_arg = str(params.get("token") or "").strip()

    if action == "cancel":
        msg = cancel_pending_git_confirmations()
        _log_ui(player, f"[GitSync] {msg}")
        return msg

    local_root = get_git_sync_local_root()
    ssh_target = get_git_sync_server_ssh()
    server_root = get_git_sync_server_root()
    connect_timeout = get_git_sync_ssh_timeout()

    try:
        repos = discover_repos(local_root, repo=repo_arg, include_all=include_all)
    except ValueError as exc:
        return str(exc)

    if not repos:
        if repo_arg:
            return f"Repository '{repo_arg}' was not found in {local_root}."
        return f"No matching Git repositories found in {local_root}."

    if action in ("list", "projects"):
        lines = []
        for r in repos:
            st = inspect_host_repo(local_root, r, fetch=False)
            lines.append(f"{r} [{st.branch or '?'}]")
        _log_ui(player, "[GitSync] Projects: " + ", ".join(lines))
        return f"Found {len(repos)} active project(s) in {local_root.name}: {', '.join(repos)}."

    server_online = _probe_server_online(ssh_target, connect_timeout=connect_timeout)

    if action == "restart_service":
        pending_restart = _RESTART_GATE.get(repo_arg)
        target_repo = repo_arg or (pending_restart.repo if pending_restart else "")
        service = _SERVER_REPO_SERVICES.get(target_repo.lower().strip()) if target_repo else None
        if not service:
            return f"No server systemd service is configured for '{target_repo or 'unknown'}'."
        if not server_online:
            return "Server is offline; cannot restart remote service right now."
        if not confirmed or pending_restart is None:
            _RESTART_GATE.register(
                PendingServerRestart(repo=target_repo, service=service, created_at=time.monotonic())
            )
            return (
                f"HALTED: Ready to restart {service} on the server for {target_repo}. "
                f"Ask the user out loud if they want to restart it and STOP. "
                f"DO NOT pass confirmed=true until the user confirms in their next turn."
            )
        elapsed = time.monotonic() - pending_restart.created_at
        if elapsed < _RESTART_GATE.min_delay:
            return "REJECTED: Automatic self-confirmation detected. Ask the user out loud and wait for their reply."
        if elapsed > _RESTART_GATE.max_window:
            _RESTART_GATE.pop(pending_restart.repo)
            return f"Confirmation expired for restarting {pending_restart.service}. Ask again before restarting."
        ok, msg = _restart_server_service(ssh_target, pending_restart.service, connect_timeout=connect_timeout)
        _RESTART_GATE.pop(pending_restart.repo)
        _log_ui(player, f"[GitSync] {msg}")
        return msg if ok else f"Failed to restart {pending_restart.service} on Server: {msg}"

    if action == "push" and confirmed:
        pending = _PUSH_GATE.get(repo=repo_arg, token=token_arg)
        if pending is None:
            return "No pending Git push confirmation found. Run a sync or push preview first."

        elapsed = time.monotonic() - pending.created_at
        if elapsed < _PUSH_GATE.min_delay:
            return "REJECTED: Automatic self-confirmation detected. Ask the user out loud and wait for their reply."
        if elapsed > _PUSH_GATE.max_window:
            _PUSH_GATE.pop(pending.repo)
            return f"Confirmation expired for {pending.repo}. Run sync again to get a fresh preview."

        host_now = inspect_host_repo(local_root, pending.repo, fetch=True)
        srv_now = (
            inspect_server_repo(ssh_target, server_root, pending.repo, fetch=True, connect_timeout=connect_timeout)
            if server_online
            else SideStatus(side="server", state="OFFLINE")
        )
        ev_now = evaluate_repo(pending.repo, host_now, srv_now, server_online)
        if ev_now["outcome"] != "PUSH_PREVIEW_REQUIRED" or ev_now["plan_hash"] != pending.plan_hash:
            _PUSH_GATE.pop(pending.repo)
            return (
                f"ABORTED: Repository state for {pending.repo} changed since preview "
                f"(current outcome: {ev_now['outcome']}). {ev_now.get('reason', '')}".strip()
            )

        ok, push_msg = _push_side(
            side=pending.side,
            local_root=local_root,
            ssh_target=ssh_target,
            remote_root=server_root,
            repo_name=pending.repo,
            branch=pending.branch,
            needs_upstream=pending.needs_upstream,
            connect_timeout=connect_timeout,
        )
        _PUSH_GATE.pop(pending.repo)
        if not ok:
            _log_ui(player, f"[GitSync] Push failed for {pending.repo}: {push_msg}")
            return f"Push failed for {pending.repo}: {push_msg}"

        other = srv_now if pending.side == "host" else host_now
        post_note = ""
        if (
            (pending.side == "host" and server_online or pending.side == "server")
            and other.state in ("CLEAN_SYNCED", "BEHIND_CLEAN")
            and other.branch == pending.branch
        ):
            if pending.side == "host":
                p_ok, _ = _pull_ff_only_server(ssh_target, server_root, pending.repo, connect_timeout)
                if p_ok:
                    post_note = " Server fast-forwarded to match." + _queue_server_restart_prompt(pending.repo)
                else:
                    post_note = " Server post-push pull skipped."
            else:
                p_ok, _ = _pull_ff_only_host(local_root, pending.repo)
                post_note = " Host PC fast-forwarded to match." if p_ok else " Host PC post-push pull skipped."

        _log_ui(player, f"[GitSync] {push_msg}{post_note}")
        return f"{push_msg}{post_note}"

    do_pull = action in ("sync", "pull")
    pulled: list[str] = []
    up_to_date: list[str] = []
    blocked: list[str] = []
    dirty_list: list[str] = []
    dirty_compact: list[str] = []
    push_previews: list[dict] = []
    restart_prompts: list[str] = []

    def _inspect_one(repo_name: str) -> tuple[str, SideStatus, SideStatus]:
        h_st = inspect_host_repo(local_root, repo_name, fetch=True)
        s_st = (
            inspect_server_repo(ssh_target, server_root, repo_name, fetch=True, connect_timeout=connect_timeout)
            if server_online
            else SideStatus(side="server", state="OFFLINE")
        )
        return repo_name, h_st, s_st

    max_workers = min(6, max(1, len(repos)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        inspected = list(pool.map(_inspect_one, repos))

    for r, host_st, srv_st in inspected:
        ev = evaluate_repo(r, host_st, srv_st, server_online)
        outcome = ev["outcome"]

        if outcome == "UP_TO_DATE":
            up_to_date.append(r)
        elif outcome == "PULL_FF_ONLY":
            if do_pull:
                notes = []
                if ev["pull_host"]:
                    ok, msg = _pull_ff_only_host(local_root, r)
                    notes.append("host" if ok else f"host-pull-failed({msg})")
                if ev["pull_server"]:
                    ok, msg = _pull_ff_only_server(ssh_target, server_root, r, connect_timeout)
                    notes.append("server" if ok else f"server-pull-failed({msg})")
                    if ok:
                        rp = _queue_server_restart_prompt(r)
                        if rp:
                            restart_prompts.append(rp.strip())
                pulled.append(f"{r} ({'+'.join(notes)})")
            else:
                behind_sides = [s for s, flag in (("host", ev["pull_host"]), ("server", ev["pull_server"])) if flag]
                pulled.append(f"{r} (behind on {'+'.join(behind_sides)})")
        elif outcome in ("BLOCKED", "BLOCKED_BOTH_CHANGED"):
            blocked.append(ev["reason"])
        elif outcome == "DIRTY_NEEDS_COMMIT":
            dirty_list.append(ev["reason"])
            d_st = host_st if ev.get("side") == "host" else srv_st
            d_count = len(d_st.staged_files) + len(d_st.modified_files) + len(d_st.untracked_files)
            dirty_compact.append(f"{r} ({ev.get('side', 'host')}:{d_st.branch or '?'}, {d_count} files)")
        elif outcome == "PUSH_PREVIEW_REQUIRED":
            push_previews.append(ev)

    srv_note = "Server online" if server_online else "Server offline (skipped)"
    ui_parts = [f"{srv_note} | {len(repos)} repos: {len(up_to_date)} synced"]
    if pulled:
        ui_parts.append(f"{len(pulled)} {'pulled' if do_pull else 'behind'}")
    if dirty_compact:
        ui_parts.append(f"{len(dirty_compact)} dirty")
    if push_previews:
        ui_parts.append(f"{len(push_previews)} ready to push")
    if blocked:
        ui_parts.append(f"{len(blocked)} blocked")
    _log_ui(player, "[GitSync] " + ", ".join(ui_parts))
    if dirty_compact:
        _log_ui(player, "[GitSync] Uncommitted: " + _join_bounded_items(dirty_compact))
    if push_previews:
        push_items = [f"{ev['repo']} ({ev['push_side']}:{_format_branch_label(ev['branch'])})" for ev in push_previews]
        _log_ui(player, "[GitSync] Unpushed: " + _join_bounded_items(push_items))

    summary_parts = [f"{srv_note}. Checked {len(repos)} repo(s)."]
    if pulled:
        summary_parts.append(f"{'Pulled' if do_pull else 'Behind'}: {', '.join(pulled)}.")
    if up_to_date:
        summary_parts.append(f"Up to date: {len(up_to_date)}.")
    if dirty_list:
        summary_parts.append("Uncommitted changes: " + " ".join(dirty_list[:3]))
        if len(dirty_list) > 3:
            summary_parts.append(f"(+{len(dirty_list) - 3} more dirty repo(s) in log.)")
    if blocked:
        summary_parts.append("Blocked: " + " ".join(blocked[:3]))

    if push_previews and action in ("sync", "push") and (len(push_previews) == 1 or repo_arg):
        ev = push_previews[0]
        _PUSH_GATE.register(
            PendingGitPush(
                token=ev["token"],
                plan_hash=ev["plan_hash"],
                repo=ev["repo"],
                side=ev["push_side"],
                branch=ev["branch"],
                needs_upstream=ev["needs_upstream"],
                created_at=time.monotonic(),
            )
        )
        prefix = (" ".join(blocked + dirty_list) + " ") if (blocked or dirty_list) else ""
        return prefix + _build_halted_preview(ev)

    if push_previews:
        names = [f"{ev['repo']} ({ev['push_side']}:{_format_branch_label(ev['branch'])})" for ev in push_previews]
        summary_parts.append(f"Unpushed commits ready to preview/push: {', '.join(names)}.")
    if restart_prompts:
        summary_parts.extend(restart_prompts)

    return " ".join(summary_parts)
