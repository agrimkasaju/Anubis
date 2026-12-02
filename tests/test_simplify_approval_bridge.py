"""Tests for Stage 2 Simplify resume upload isolation, ordering, fail-open, and retry endpoints."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

ANUBIS_DIR = Path(__file__).resolve().parent.parent
if str(ANUBIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANUBIS_DIR))

import job_approval  # noqa: E402
import orion_dashboard  # noqa: E402
from job_approval import SimplifyUploadResult  # noqa: E402


class _FakeBridge:
    def __init__(self, pending_job=None, candidate=None):
        self.pending_job = pending_job
        self.candidate = candidate
        self.resolved_calls: list[bool] = []
        self.applied_keys: list[str] = []

    def get_pending_job(self):
        return self.pending_job

    def resolve_approval(self, approved: bool):
        self.resolved_calls.append(approved)

    def apply_candidate(self, job_key: str):
        self.applied_keys.append(job_key)
        return self.candidate


def _make_pdf(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
    return path


def _invoke_post(path: str, body: dict):
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    raw_body = json.dumps(body).encode("utf-8")
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw_body)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(raw_body)
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: True

    captured: dict[str, object] = {}

    def fake_send_json(payload, status=200):
        captured["status"] = status
        captured["payload"] = payload

    handler._send_json = fake_send_json
    handler.do_POST()
    return captured["status"], captured["payload"]


def _invoke_get(path: str):
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    handler.path = path
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: True

    captured: dict[str, object] = {}

    def fake_send_json(payload, status=200):
        captured["status"] = status
        captured["payload"] = payload

    handler._send_json = fake_send_json
    handler.do_GET()
    return captured["status"], captured["payload"]


def test_stage1_direct_apply_and_skip_never_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    upload_calls: list[Path] = []
    monkeypatch.setattr(
        job_approval,
        "upload_resume_to_simplify",
        lambda pdf, **kw: upload_calls.append(Path(pdf))
        or SimplifyUploadResult(status="uploaded", ok=True, uploaded_filename="Agrim_Kasaju_Resume.pdf"),
    )
    monkeypatch.setattr(orion_dashboard, "record_job_history", lambda *a, **kw: {})

    fake_bridge = _FakeBridge(
        pending_job={
            "job_key": "nvidia_swe",
            "company": "NVIDIA",
            "title": "SWE Intern",
            "apply_url": "https://example.com/job",
            "stage": "review",
            "resume_pdf": "output/NVIDIA_Resume.pdf",
        },
        candidate={
            "job_key": "acme_intern",
            "company": "Acme",
            "title": "Intern",
            "url": "https://example.com/acme",
        },
    )
    monkeypatch.setattr(orion_dashboard, "bridge", fake_bridge)

    # 1. Stage 1 Direct Apply (/api/job/apply) must NEVER call uploader
    st, payload = _invoke_post("/api/job/apply", {"job_key": "acme_intern"})
    assert st == 200
    assert payload["status"] == "applied"
    assert upload_calls == []

    # 2. Stage 2 Skip (/api/job/resolve approved=False) must NEVER call uploader
    st, payload = _invoke_post("/api/job/resolve", {"approved": False})
    assert st == 200
    assert payload["approved"] is False
    assert upload_calls == []

    # 3. Legacy stage="screen" approval must NEVER call uploader
    fake_bridge.pending_job = {
        "job_key": "screen_job",
        "company": "Acme",
        "title": "Intern",
        "stage": "screen",
    }
    st, payload = _invoke_post("/api/job/resolve", {"approved": True})
    assert st == 200
    assert payload["approved"] is True
    assert upload_calls == []


def test_stage2_approval_uploads_before_opening_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_dir = tmp_path / "ai_job_search"
    out_dir = app_dir / "output"
    pdf = _make_pdf(out_dir / "NVIDIA_Resume.pdf")
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_APP_DIR", app_dir)
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_OUTPUT_DIR", out_dir)

    order: list[str] = []
    recorded: list[tuple[dict, str]] = []

    def fake_upload(pdf_path, **kw):
        order.append("upload")
        assert Path(pdf_path) == pdf.resolve()
        return SimplifyUploadResult(
            status="uploaded",
            ok=True,
            source_pdf=str(pdf_path),
            uploaded_filename="Agrim_Kasaju_Resume.pdf",
            sha256="abc",
        )

    monkeypatch.setattr(job_approval, "upload_resume_to_simplify", fake_upload)
    monkeypatch.setattr(job_approval.webbrowser, "open", lambda url: order.append("webbrowser.open") or True)
    monkeypatch.setattr(job_approval.subprocess, "Popen", lambda *a, **kw: order.append("xdg-open"))
    monkeypatch.setattr(job_approval, "record_job_history", lambda d, s: recorded.append((d, s)) or d)

    fake_bridge = _FakeBridge(
        pending_job={
            "job_key": "nvidia_swe",
            "company": "NVIDIA",
            "title": "SWE Intern",
            "apply_url": "https://nvidia.example.com/apply",
            "stage": "review",
            "resume_pdf": "output/NVIDIA_Resume.pdf",
        }
    )
    monkeypatch.setattr(orion_dashboard, "bridge", fake_bridge)

    st, payload = _invoke_post("/api/job/resolve", {"approved": True})
    assert st == 200
    assert payload["approved"] is True
    assert payload["simplify_upload"]["ok"] is True
    assert order == ["upload", "webbrowser.open", "xdg-open"]
    assert fake_bridge.resolved_calls == [True]
    assert recorded[0][1] == "applied"
    assert recorded[0][0]["simplify_upload"]["status"] == "uploaded"


@pytest.mark.parametrize(
    "upload_side_effect,expected_hint",
    [
        (
            SimplifyUploadResult(status="auth_required", ok=False, needs_login=True, message="Login required"),
            "Connect Simplify",
        ),
        (
            SimplifyUploadResult(status="timeout", ok=False, message="Timed out"),
            "fallback",
        ),
        (
            RuntimeError("unexpected crash"),
            "fallback",
        ),
    ],
)
def test_stage2_approval_fails_open_on_upload_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    upload_side_effect,
    expected_hint: str,
) -> None:
    app_dir = tmp_path / "ai_job_search"
    out_dir = app_dir / "output"
    _make_pdf(out_dir / "Uber_Resume.pdf")
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_APP_DIR", app_dir)
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_OUTPUT_DIR", out_dir)

    opened: list[str] = []
    recorded: list[dict] = []

    def fake_upload(*args, **kwargs):
        if isinstance(upload_side_effect, Exception):
            raise upload_side_effect
        return upload_side_effect

    monkeypatch.setattr(job_approval, "upload_resume_to_simplify", fake_upload)
    monkeypatch.setattr(job_approval.webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setattr(job_approval.subprocess, "Popen", lambda *a, **kw: None)
    monkeypatch.setattr(job_approval, "record_job_history", lambda d, s: recorded.append(d) or d)

    fake_bridge = _FakeBridge()
    res = job_approval.finalize_tailored_approval(
        {
            "job_key": "uber_intern",
            "company": "Uber",
            "title": "SWE Intern",
            "apply_url": "https://uber.example.com/jobs/1",
            "stage": "review",
            "resume_pdf": "output/Uber_Resume.pdf",
        },
        open_desktop=True,
        bridge_obj=fake_bridge,
    )

    assert res["approved"] is True
    assert expected_hint in res["message"]
    assert res["simplify_upload"]["ok"] is False
    assert opened == ["https://uber.example.com/jobs/1"]
    assert fake_bridge.resolved_calls == [True]
    assert recorded[0]["simplify_upload"]["ok"] is False


def test_simplify_status_and_retry_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app_dir = tmp_path / "ai_job_search"
    out_dir = app_dir / "output"
    pdf = _make_pdf(out_dir / "Meta_Resume.pdf")
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_APP_DIR", app_dir)
    monkeypatch.setattr(job_approval, "is_session_configured", lambda: True)
    monkeypatch.setattr(job_approval, "is_auto_upload_enabled", lambda: True)
    monkeypatch.setattr(job_approval, "get_upload_filename", lambda: "Agrim_Kasaju_Resume.pdf")

    st, status_payload = _invoke_get("/api/simplify/status")
    assert st == 200
    assert status_payload["configured"] is True
    assert status_payload["upload_filename"] == "Agrim_Kasaju_Resume.pdf"

    monkeypatch.setattr(
        job_approval,
        "get_job_history",
        lambda: {"applied": [{"job_key": "meta_intern", "resume_pdf": "output/Meta_Resume.pdf"}], "skipped": []},
    )
    updated_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        job_approval,
        "update_simplify_upload_status",
        lambda k, v: updated_calls.append((k, v)) or {"job_key": k, "simplify_upload": v},
    )

    def fake_retry_upload(path, **kwargs):
        assert Path(path) == pdf.resolve()
        assert kwargs.get("force") is True
        return SimplifyUploadResult(
            status="uploaded",
            ok=True,
            uploaded_filename="Agrim_Kasaju_Resume.pdf",
            message="Uploaded Agrim_Kasaju_Resume.pdf to Simplify.",
        )

    monkeypatch.setattr(job_approval, "upload_resume_to_simplify", fake_retry_upload)

    st, retry_payload = _invoke_post("/api/simplify/upload", {"job_key": "meta_intern"})
    assert st == 200
    assert retry_payload["ok"] is True
    assert updated_calls[0][0] == "meta_intern"
    assert updated_calls[0][1]["status"] == "uploaded"


def test_get_job_history_annotates_resume_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import job_history

    out_dir = tmp_path / "output"
    _make_pdf(out_dir / "NVIDIA_Resume.pdf")
    hist_file = tmp_path / "job_history.json"
    app_file = tmp_path / "applied_jobs.json"
    hist_file.write_text(
        json.dumps(
            [
                {"job_key": "nv", "status": "applied", "resume_pdf": "output/Nvidia_Resume.pdf", "timestamp": 2},
                {"job_key": "miss", "status": "applied", "resume_pdf": "output/Missing_Resume.pdf", "timestamp": 1},
            ]
        ),
        encoding="utf-8",
    )
    app_file.write_text("[]", encoding="utf-8")

    monkeypatch.setattr(job_history, "OUTPUT_DIR", out_dir)
    monkeypatch.setattr(job_history, "HISTORY_FILE", hist_file)
    monkeypatch.setattr(job_history, "APPLIED_FILE", app_file)

    res = job_history.get_job_history()
    by_key = {item["job_key"]: item for item in res["applied"]}
    assert by_key["nv"]["resume_exists"] is True
    assert by_key["miss"]["resume_exists"] is False


def test_simplify_login_surfaces_immediate_launch_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(job_approval, "_LOGIN_IN_PROGRESS", False)
    monkeypatch.setattr(job_approval, "_LAST_LOGIN_ERROR", "")
    monkeypatch.setattr(job_approval, "_LOGIN_STARTUP_GRACE_SEC", 0.2)
    monkeypatch.setattr(job_approval, "is_session_configured", lambda: False)
    monkeypatch.setattr(
        job_approval,
        "interactive_login",
        lambda timeout_sec=300.0: (_ for _ in ()).throw(ModuleNotFoundError("No module named 'playwright'")),
    )

    st, payload = _invoke_post("/api/simplify/login", {})
    assert st == 500
    assert payload["ok"] is False
    assert payload["login_in_progress"] is False
    assert "No module named 'playwright'" in payload["error"]

    st_status, status_payload = _invoke_get("/api/simplify/status")
    assert st_status == 200
    assert status_payload["login_in_progress"] is False
    assert "No module named 'playwright'" in (status_payload["last_error"] or "")


def test_simplify_login_starts_async_and_guards_concurrent_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    entered = threading.Event()
    release = threading.Event()

    def fake_interactive_login(timeout_sec: float = 300.0):
        entered.set()
        release.wait(timeout=2.0)
        return {"ok": True, "configured": True, "message": "Simplify session authenticated and saved."}

    monkeypatch.setattr(job_approval, "_LOGIN_IN_PROGRESS", False)
    monkeypatch.setattr(job_approval, "_LAST_LOGIN_ERROR", "")
    monkeypatch.setattr(job_approval, "_LOGIN_STARTUP_GRACE_SEC", 0.05)
    monkeypatch.setattr(job_approval, "interactive_login", fake_interactive_login)

    try:
        st, payload = _invoke_post("/api/simplify/login", {})
        assert st == 200
        assert payload["ok"] is True
        assert payload["status"] == "login_started"
        assert payload["login_in_progress"] is True
        assert entered.is_set()

        st_dup, dup_payload = _invoke_post("/api/simplify/login", {})
        assert st_dup == 409
        assert dup_payload["ok"] is False
        assert dup_payload["login_in_progress"] is True
    finally:
        release.set()
        # Give background worker a brief moment to clear _LOGIN_IN_PROGRESS
        deadline = 50
        while job_approval.get_simplify_status()["login_in_progress"] and deadline > 0:
            threading.Event().wait(0.01)
            deadline -= 1

    assert job_approval.get_simplify_status()["login_in_progress"] is False
