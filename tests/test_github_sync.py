"""Regression tests for Host + Server + GitHub synchronizer (actions/github_sync.py)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from actions import github_sync as gs


def _make_repo(root: Path, name: str) -> Path:
    repo = root / name
    (repo / ".git").mkdir(parents=True)
    return repo


def _setup_env(monkeypatch, tmp_path: Path, *, ssh_target: str = "testuser@100.64.0.1"):
    gs._PUSH_GATE.clear()
    monkeypatch.setattr(gs, "get_git_sync_local_root", lambda: tmp_path)
    monkeypatch.setattr(gs, "get_git_sync_server_ssh", lambda: ssh_target)
    monkeypatch.setattr(gs, "get_git_sync_server_root", lambda: "~/Downloads")
    monkeypatch.setattr(gs, "get_git_sync_owner", lambda: "agrimkasaju")
    monkeypatch.setattr(gs, "get_git_sync_repos", lambda: [])
    monkeypatch.setattr(gs, "get_git_sync_ssh_timeout", lambda: 3)


def test_discover_repos_filters_by_owner_and_blocks_traversal(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    _make_repo(tmp_path, "Anubis")
    _make_repo(tmp_path, "cosmic-applets")
    outside = tmp_path.parent / "outside_repo"
    (outside / ".git").mkdir(parents=True)
    (tmp_path / "escape_link").symlink_to(outside)

    def _fake_git(repo_path, args, timeout=20):
        if args == ["remote", "get-url", "origin"]:
            if repo_path.name == "Anubis":
                return subprocess.CompletedProcess([], 0, "git@github.com:agrimkasaju/Anubis.git\n", "")
            return subprocess.CompletedProcess([], 0, "https://github.com/pop-os/cosmic-applets.git\n", "")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gs, "_run_local_git", _fake_git)

    assert gs.discover_repos(tmp_path) == ["Anubis"]
    assert gs.discover_repos(tmp_path, include_all=True) == ["Anubis", "cosmic-applets"]

    for bad in ("../outside_repo", "-oProxyCommand=foo", "a/b", "escape_link"):
        with pytest.raises(ValueError):
            gs.discover_repos(tmp_path, repo=bad)


def test_parse_porcelain_v2_z_handles_spaces_renames_and_untracked():
    raw = (
        "# branch.oid abc1234\0"
        "# branch.head feat/my branch\0"
        "# branch.upstream origin/feat/my branch\0"
        "# branch.ab +2 -1\0"
        "1 .M N... 100644 100644 100644 aaa bbb file with spaces.py\0"
        "2 R. N... 100644 100644 100644 aaa bbb R100 new name.py\0old name.py\0"
        "? .env.local\0"
    )
    parsed = gs._parse_porcelain_v2_z(raw)
    assert parsed["branch"] == "feat/my branch"
    assert parsed["head_sha"] == "abc1234"
    assert parsed["ahead"] == 2
    assert parsed["behind"] == 1
    assert parsed["modified"] == ["file with spaces.py"]
    assert parsed["staged"] == ["new name.py"]
    assert parsed["untracked"] == [".env.local"]


def test_state_matrix_clean_pull_conflict_and_offline(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    _make_repo(tmp_path, "Anubis")

    # 1. Both clean & synced
    ev1 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "CLEAN_SYNCED", branch="main", head_sha="aaa", upstream="origin/main"),
        gs.SideStatus("server", "CLEAN_SYNCED", branch="main", head_sha="aaa", upstream="origin/main"),
        True,
    )
    assert ev1["outcome"] == "UP_TO_DATE"

    # 2. Host BEHIND_CLEAN, Server CLEAN_SYNCED -> PULL_FF_ONLY on host
    ev2 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "BEHIND_CLEAN", branch="main", head_sha="aaa", upstream="origin/main", behind=2),
        gs.SideStatus("server", "CLEAN_SYNCED", branch="main", head_sha="bbb", upstream="origin/main"),
        True,
    )
    assert ev2 == {"outcome": "PULL_FF_ONLY", "repo": "Anubis", "pull_host": True, "pull_server": False}

    # 3. Both Host and Server have different changes -> BLOCKED_BOTH_CHANGED
    ev3 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "AHEAD_CLEAN", branch="main", head_sha="aaa", upstream="origin/main", ahead=1, unpushed_commits=["aaa host fix"]),
        gs.SideStatus("server", "AHEAD_CLEAN", branch="main", head_sha="bbb", upstream="origin/main", ahead=1, unpushed_commits=["bbb srv fix"]),
        True,
    )
    assert ev3["outcome"] == "BLOCKED_BOTH_CHANGED"

    # 4. Host dirty + Server ahead -> BLOCKED_BOTH_CHANGED
    ev4 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "DIRTY_ONLY", branch="main", head_sha="aaa", upstream="origin/main", modified_files=["main.py"]),
        gs.SideStatus("server", "AHEAD_CLEAN", branch="main", head_sha="bbb", upstream="origin/main", ahead=1, unpushed_commits=["bbb srv fix"]),
        True,
    )
    assert ev4["outcome"] == "BLOCKED_BOTH_CHANGED"

    # 5. Identical committed HEAD SHA on both sides -> single preview allowed
    ev5 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "AHEAD_CLEAN", branch="main", head_sha="ccc1234", upstream="origin/main", ahead=1, unpushed_commits=["ccc1234 same"]),
        gs.SideStatus("server", "AHEAD_CLEAN", branch="main", head_sha="ccc1234", upstream="origin/main", ahead=1, unpushed_commits=["ccc1234 same"]),
        True,
    )
    assert ev5["outcome"] == "PUSH_PREVIEW_REQUIRED"
    assert any("identical commit" in n.lower() for n in ev5["notes"])

    # 6. Diverged / behind_dirty -> BLOCKED
    ev6 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "DIVERGED", branch="main", head_sha="aaa", upstream="origin/main", ahead=1, behind=1),
        gs.SideStatus("server", "CLEAN_SYNCED", branch="main", head_sha="bbb", upstream="origin/main"),
        True,
    )
    assert ev6["outcome"] == "BLOCKED"

    # 7. Server offline + Host ahead -> PUSH_PREVIEW_REQUIRED with offline warning
    ev7 = gs.evaluate_repo(
        "Anubis",
        gs.SideStatus("host", "AHEAD_CLEAN", branch="feat/x", head_sha="ddd", upstream="origin/feat/x", ahead=1, unpushed_commits=["ddd feat"]),
        gs.SideStatus("server", "OFFLINE"),
        False,
    )
    assert ev7["outcome"] == "PUSH_PREVIEW_REQUIRED"
    assert ev7["branch"] == "feat/x"
    assert any("offline" in n.lower() for n in ev7["notes"])


def test_secret_candidate_flagged_and_never_pushed(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    _make_repo(tmp_path, "Anubis")

    monkeypatch.setattr(gs, "discover_repos", lambda *a, **kw: ["Anubis"])
    monkeypatch.setattr(gs, "_probe_server_online", lambda *a, **kw: False)
    monkeypatch.setattr(
        gs,
        "inspect_host_repo",
        lambda *a, **kw: gs.SideStatus(
            "host",
            "DIRTY_ONLY",
            branch="main",
            head_sha="aaa",
            upstream="origin/main",
            untracked_files=[".env", "config/api_keys.json"],
            secret_files=[".env", "config/api_keys.json"],
        ),
    )

    res = gs.github_sync({"action": "sync", "repo": "Anubis"})
    assert "SENSITIVE FILES DETECTED" in res
    assert ".env" in res
    assert gs._PUSH_GATE.get("Anubis") is None


def test_confirmation_gate_timing_toctou_and_post_push_ff_pull(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    _make_repo(tmp_path, "Anubis")

    now = [100.0]
    monkeypatch.setattr(gs.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gs, "discover_repos", lambda *a, **kw: ["Anubis"])
    monkeypatch.setattr(gs, "_probe_server_online", lambda *a, **kw: True)

    host_state = [
        gs.SideStatus("host", "AHEAD_CLEAN", branch="feat/sync", head_sha="111aaa", upstream="origin/feat/sync", ahead=1, unpushed_commits=["111aaa add sync"])
    ]
    srv_state = [
        gs.SideStatus("server", "CLEAN_SYNCED", branch="feat/sync", head_sha="000000", upstream="origin/feat/sync")
    ]
    monkeypatch.setattr(gs, "inspect_host_repo", lambda *a, **kw: host_state[0])
    monkeypatch.setattr(gs, "inspect_server_repo", lambda *a, **kw: srv_state[0])

    pushed_calls = []
    pulled_server_calls = []
    monkeypatch.setattr(gs, "_push_side", lambda **kw: (pushed_calls.append(kw), (True, f"Pushed {kw['repo_name']} ({kw['branch']}) from {kw['side']}."))[1])
    monkeypatch.setattr(gs, "_pull_ff_only_server", lambda *a: (pulled_server_calls.append(a), (True, "Updated"))[1])

    # 1. Initial sync returns HALTED preview explicitly naming non-main branch
    r1 = gs.github_sync({"action": "sync", "repo": "Anubis"})
    assert r1.startswith("HALTED:")
    assert "feat/sync (non-main)" in r1
    assert not pushed_calls

    # 2. Too-fast self-confirmation (< 0.5s) is REJECTED
    now[0] = 100.2
    r_fast = gs.github_sync({"action": "push", "repo": "Anubis", "confirmed": True})
    assert r_fast.startswith("REJECTED:")
    assert not pushed_calls

    # 3. TOCTOU: if host gains a dirty file before confirm, push is ABORTED
    now[0] = 102.0
    host_state[0] = gs.SideStatus("host", "AHEAD_AND_DIRTY", branch="feat/sync", head_sha="111aaa", upstream="origin/feat/sync", ahead=1, modified_files=["main.py"], unpushed_commits=["111aaa add sync"])
    r_toctou = gs.github_sync({"action": "push", "repo": "Anubis", "confirmed": True})
    assert r_toctou.startswith("ABORTED:")
    assert not pushed_calls

    # 4. Re-preview cleanly, then confirm after 1.0s -> pushes and ff-pulls server
    host_state[0] = gs.SideStatus("host", "AHEAD_CLEAN", branch="feat/sync", head_sha="111aaa", upstream="origin/feat/sync", ahead=1, unpushed_commits=["111aaa add sync"])
    r_preview = gs.github_sync({"action": "push", "repo": "Anubis"})
    assert r_preview.startswith("HALTED:")

    now[0] = 103.5
    r_ok = gs.github_sync({"action": "push", "repo": "Anubis", "confirmed": True})
    assert "Pushed Anubis (feat/sync)" in r_ok
    assert "Server fast-forwarded" in r_ok
    assert len(pushed_calls) == 1
    assert len(pulled_server_calls) == 1


def test_ssh_command_uses_hardened_non_interactive_argv(monkeypatch):
    seen = {}

    def _fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(gs.subprocess, "run", _fake_run)
    gs._run_remote_cmd("testuser@100.64.0.1", "true", connect_timeout=3)

    argv = seen["argv"]
    assert argv[0] == "ssh"
    assert "BatchMode=yes" in argv
    assert "ConnectTimeout=3" in argv
    assert "--" in argv
    assert seen["kwargs"].get("shell", False) is False
    assert seen["kwargs"]["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_inspect_server_repo_uses_single_ssh_call_and_parses_b64_bundle(monkeypatch):
    import base64

    calls = []
    porcelain = (
        "# branch.oid deadbeef1234\0"
        "# branch.head main\0"
        "# branch.upstream origin/main\0"
        "# branch.ab +1 -0\0"
    )
    b64 = base64.b64encode(porcelain.encode("utf-8")).decode("ascii")
    bundle = f"__GS_STATUS_B64__\n{b64}\n__GS_LOG__\ndeadbeef1234 remote commit\n"

    def _fake_remote(ssh_target, remote_cmd, connect_timeout=3, timeout=20):
        calls.append(remote_cmd)
        return subprocess.CompletedProcess(["ssh"], 0, bundle, "")

    monkeypatch.setattr(gs, "_run_remote_cmd", _fake_remote)
    st = gs.inspect_server_repo("testuser@100.64.0.1", "~/Downloads", "Anubis", fetch=True)

    assert len(calls) == 1
    assert st.state == "AHEAD_CLEAN"
    assert st.branch == "main"
    assert st.ahead == 1
    assert st.unpushed_commits == ["deadbeef1234 remote commit"]


def test_ui_log_bounded_at_whole_items_without_midword_cut(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    repos = [f"project_{i}" for i in range(6)]
    for r in repos:
        _make_repo(tmp_path, r)

    monkeypatch.setattr(gs, "discover_repos", lambda *a, **kw: repos)
    monkeypatch.setattr(gs, "_probe_server_online", lambda *a, **kw: True)
    monkeypatch.setattr(
        gs,
        "inspect_host_repo",
        lambda *a, **kw: gs.SideStatus("host", "DIRTY_ONLY", branch="main", head_sha="aaa", upstream="origin/main", modified_files=["a.py", "b.py"]),
    )
    monkeypatch.setattr(
        gs,
        "inspect_server_repo",
        lambda *a, **kw: gs.SideStatus("server", "CLEAN_SYNCED", branch="main", head_sha="aaa", upstream="origin/main"),
    )

    logged = []
    fake_player = SimpleNamespace(write_log=lambda msg: logged.append(msg))
    gs.github_sync({"action": "status"}, player=fake_player)

    assert len(logged) == 2
    assert logged[0] == "[GitSync] Server online | 6 repos: 0 synced, 6 dirty"
    assert logged[1].startswith("[GitSync] Uncommitted: ")
    assert "project_0 (host:main, 2 files)" in logged[1]


def test_ignored_untracked_artifacts_do_not_block_sync():
    raw = (
        "# branch.oid abc1234\0"
        "# branch.head main\0"
        "# branch.upstream origin/main\0"
        "# branch.ab +0 -0\0"
        "? .claudedocs/\0"
        "? __pycache__/mod.pyc\0"
        "? ai_job_search/job_history.lock\0"
    )
    parsed = gs._parse_porcelain_v2_z(raw)
    assert parsed["untracked"] == []
    assert gs._classify_side_state(parsed, False) == "CLEAN_SYNCED"


def test_server_pull_prompts_optional_service_restart_and_confirms(monkeypatch, tmp_path):
    _setup_env(monkeypatch, tmp_path)
    _make_repo(tmp_path, "Anubis")
    gs._RESTART_GATE.clear()

    now = [500.0]
    monkeypatch.setattr(gs.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(gs, "discover_repos", lambda *a, **kw: ["Anubis"])
    monkeypatch.setattr(gs, "_probe_server_online", lambda *a, **kw: True)
    monkeypatch.setattr(
        gs,
        "inspect_host_repo",
        lambda *a, **kw: gs.SideStatus("host", "CLEAN_SYNCED", branch="main", head_sha="bbb", upstream="origin/main"),
    )
    monkeypatch.setattr(
        gs,
        "inspect_server_repo",
        lambda *a, **kw: gs.SideStatus("server", "BEHIND_CLEAN", branch="main", head_sha="aaa", upstream="origin/main", behind=1),
    )
    monkeypatch.setattr(gs, "_pull_ff_only_server", lambda *a: (True, "Updated"))

    remote_cmds = []

    def _fake_remote(ssh_target, remote_cmd, connect_timeout=3, timeout=20):
        remote_cmds.append(remote_cmd)
        return subprocess.CompletedProcess(["ssh"], 0, "active\n", "")

    monkeypatch.setattr(gs, "_run_remote_cmd", _fake_remote)

    # 1. Server pull of Anubis asks if user wants to restart anubis.service
    r_sync = gs.github_sync({"action": "sync", "repo": "Anubis"})
    assert "restart anubis.service" in r_sync
    assert gs._RESTART_GATE.get("Anubis") is not None
    assert remote_cmds == []

    # 2. Same-turn self-confirmation (< 0.5s) is REJECTED
    now[0] = 500.2
    r_fast = gs.github_sync({"action": "restart_service", "repo": "Anubis", "confirmed": True})
    assert r_fast.startswith("REJECTED:")
    assert remote_cmds == []

    # 3. Valid human confirmation (>= 0.5s) restarts anubis.service via SSH
    now[0] = 501.0
    r_ok = gs.github_sync({"action": "restart_service", "repo": "Anubis", "confirmed": True})
    assert "Restarted anubis.service on Server (active)." in r_ok
    assert len(remote_cmds) == 1
    assert "systemctl --user restart anubis.service" in remote_cmds[0]
    assert gs._RESTART_GATE.get("Anubis") is None

    # 4. Cancel clears pending restart
    gs._RESTART_GATE.register(gs.PendingServerRestart("Anubis", "anubis.service", 500.0))
    r_cancel = gs.github_sync({"action": "cancel"})
    assert "Cancelled 1 pending" in r_cancel
    assert gs._RESTART_GATE.get("Anubis") is None



