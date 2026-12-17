"""Tests for Stage 2 Save Copy archiving (/api/job/save_copy) and /api/job/pdf serving."""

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
import job_bridge  # noqa: E402
import job_history  # noqa: E402
import orion_dashboard  # noqa: E402
from job_approval import SimplifyUploadResult  # noqa: E402


def _make_pdf(path: Path, body: bytes = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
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


def _invoke_get_raw(path: str):
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    handler.path = path
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: True

    captured: dict[str, object] = {"headers": {}}

    def fake_send_json(payload, status=200):
        captured["status"] = status
        captured["json"] = payload

    def fake_send_response(code, message=None):
        captured["status"] = code

    def fake_send_header(key, value):
        captured["headers"][key] = value

    def fake_end_headers():
        pass

    handler._send_json = fake_send_json
    handler.send_response = fake_send_response
    handler.send_header = fake_send_header
    handler.end_headers = fake_end_headers
    handler.do_GET()
    captured["body"] = handler.wfile.getvalue()
    return captured


def _setup_temp_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    out_dir = tmp_path / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    ipc_file = tmp_path / ".orion_job_ipc.json"
    hist_file = tmp_path / "job_history.json"
    applied_file = tmp_path / "applied_jobs.json"
    lock_file = tmp_path / "job_history.lock"

    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_APP_DIR", tmp_path)
    monkeypatch.setattr(job_approval, "AI_JOB_SEARCH_OUTPUT_DIR", out_dir)
    monkeypatch.setattr(job_bridge, "IPC_FILE", ipc_file)
    monkeypatch.setattr(job_history, "OUTPUT_DIR", out_dir)
    monkeypatch.setattr(job_history, "HISTORY_FILE", hist_file)
    monkeypatch.setattr(job_history, "APPLIED_FILE", applied_file)
    monkeypatch.setattr(job_history, "LOCK_FILE", lock_file)

    bridge = job_bridge.JobSubmissionBridge()
    monkeypatch.setattr(orion_dashboard, "bridge", bridge)
    monkeypatch.setattr(job_approval, "bridge", bridge)
    return out_dir, ipc_file, hist_file, bridge


def test_save_copy_archives_pdfs_updates_ipc_and_history_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, ipc_file, hist_file, _ = _setup_temp_state(tmp_path, monkeypatch)

    _make_pdf(out_dir / "Agrim_Kasaju_Resume.pdf", b"%PDF-1.4\n%CV-NVIDIA\n%%EOF\n")
    _make_pdf(out_dir / "Agrim_Kasaju_Cover_Letter.pdf", b"%PDF-1.4\n%CL-NVIDIA\n%%EOF\n")
    _make_pdf(out_dir / "Agrim_Kasaju_Combined.pdf", b"%PDF-1.4\n%COMB-NVIDIA\n%%EOF\n")

    ipc_file.write_text(
        json.dumps(
            {
                "version": 2,
                "stage": "review",
                "status": "pending",
                "job": {
                    "stage": "review",
                    "job_key": "nvidia_swe",
                    "company": "NVIDIA",
                    "title": "SWE Intern",
                    "apply_url": "https://example.com/nvidia",
                    "resume_pdf": "output/Agrim_Kasaju_Resume.pdf",
                    "cv_pdf": "output/Agrim_Kasaju_Resume.pdf",
                    "cover_letter_pdf": "output/Agrim_Kasaju_Cover_Letter.pdf",
                    "cl_pdf": "output/Agrim_Kasaju_Cover_Letter.pdf",
                    "combined_pdf": "output/Agrim_Kasaju_Combined.pdf",
                },
            }
        ),
        encoding="utf-8",
    )

    hist_file.write_text(
        json.dumps(
            [
                {
                    "job_key": "nvidia_swe",
                    "company": "NVIDIA",
                    "title": "SWE Intern",
                    "status": "applied",
                    "resume_pdf": "output/Agrim_Kasaju_Resume.pdf",
                    "cover_letter_pdf": "output/Agrim_Kasaju_Cover_Letter.pdf",
                    "combined_pdf": "output/Agrim_Kasaju_Combined.pdf",
                }
            ]
        ),
        encoding="utf-8",
    )

    status, payload = _invoke_post("/api/job/save_copy", {})
    assert status == 200
    assert payload["status"] == "saved"
    assert payload["saved_copy"] is True

    saved_res = out_dir / "saved" / "NVIDIA_Agrim_Kasaju_Resume.pdf"
    saved_cl = out_dir / "saved" / "NVIDIA_Agrim_Kasaju_Cover_Letter.pdf"
    saved_comb = out_dir / "saved" / "NVIDIA_Agrim_Kasaju_Combined.pdf"
    assert saved_res.read_bytes() == b"%PDF-1.4\n%CV-NVIDIA\n%%EOF\n"
    assert saved_cl.read_bytes() == b"%PDF-1.4\n%CL-NVIDIA\n%%EOF\n"
    assert saved_comb.read_bytes() == b"%PDF-1.4\n%COMB-NVIDIA\n%%EOF\n"

    ipc_state = json.loads(ipc_file.read_text(encoding="utf-8"))
    assert ipc_state["job"]["saved_copy"] is True
    assert ipc_state["job"]["resume_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Resume.pdf"
    assert ipc_state["job"]["cover_letter_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Cover_Letter.pdf"
    assert ipc_state["job"]["combined_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Combined.pdf"

    hist_state = json.loads(hist_file.read_text(encoding="utf-8"))
    assert hist_state[0]["saved_copy"] is True
    assert hist_state[0]["resume_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Resume.pdf"
    assert hist_state[0]["cover_letter_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Cover_Letter.pdf"
    assert hist_state[0]["combined_pdf"] == "output/saved/NVIDIA_Agrim_Kasaju_Combined.pdf"

    # Clicking Save Copy a second time is idempotent and does not corrupt files
    status2, payload2 = _invoke_post("/api/job/save_copy", {})
    assert status2 == 200
    assert payload2["saved_copy"] is True
    assert saved_res.read_bytes() == b"%PDF-1.4\n%CV-NVIDIA\n%%EOF\n"


def test_save_copy_returns_409_when_no_pending_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_temp_state(tmp_path, monkeypatch)
    status, payload = _invoke_post("/api/job/save_copy", {})
    assert status == 409
    assert "error" in payload


def test_save_copy_then_resolve_records_archived_paths_in_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, ipc_file, hist_file, _ = _setup_temp_state(tmp_path, monkeypatch)
    _make_pdf(out_dir / "Agrim_Kasaju_Resume.pdf", b"%PDF-1.4\n%CV-STRIPE\n%%EOF\n")
    _make_pdf(out_dir / "Agrim_Kasaju_Cover_Letter.pdf", b"%PDF-1.4\n%CL-STRIPE\n%%EOF\n")
    _make_pdf(out_dir / "Agrim_Kasaju_Combined.pdf", b"%PDF-1.4\n%COMB-STRIPE\n%%EOF\n")

    ipc_file.write_text(
        json.dumps(
            {
                "version": 2,
                "stage": "review",
                "status": "pending",
                "job": {
                    "stage": "review",
                    "job_key": "stripe_intern",
                    "company": "Stripe",
                    "title": "Backend Intern",
                    "apply_url": "https://example.com/stripe",
                    "resume_pdf": "output/Agrim_Kasaju_Resume.pdf",
                    "cv_pdf": "output/Agrim_Kasaju_Resume.pdf",
                    "cover_letter_pdf": "output/Agrim_Kasaju_Cover_Letter.pdf",
                    "cl_pdf": "output/Agrim_Kasaju_Cover_Letter.pdf",
                    "combined_pdf": "output/Agrim_Kasaju_Combined.pdf",
                },
            }
        ),
        encoding="utf-8",
    )

    uploaded_sources: list[Path] = []
    monkeypatch.setattr(
        job_approval,
        "upload_resume_to_simplify",
        lambda pdf, **kw: uploaded_sources.append(Path(pdf))
        or SimplifyUploadResult(status="uploaded", ok=True, uploaded_filename="Agrim_Kasaju_Resume.pdf"),
    )
    monkeypatch.setattr(job_approval.webbrowser, "open", lambda *a, **kw: True)
    monkeypatch.setattr(job_approval.subprocess, "Popen", lambda *a, **kw: None)

    st_save, _ = _invoke_post("/api/job/save_copy", {})
    assert st_save == 200

    st_res, res_payload = _invoke_post("/api/job/resolve", {"approved": True})
    assert st_res == 200
    assert res_payload["approved"] is True
    assert uploaded_sources == [(out_dir / "saved" / "Stripe_Agrim_Kasaju_Resume.pdf").resolve()]

    hist = json.loads(hist_file.read_text(encoding="utf-8"))
    assert len(hist) == 1
    assert hist[0]["saved_copy"] is True
    assert hist[0]["resume_pdf"] == "output/saved/Stripe_Agrim_Kasaju_Resume.pdf"
    assert hist[0]["cover_letter_pdf"] == "output/saved/Stripe_Agrim_Kasaju_Cover_Letter.pdf"
    assert hist[0]["combined_pdf"] == "output/saved/Stripe_Agrim_Kasaju_Combined.pdf"


def test_get_job_pdf_serves_fixed_and_saved_paths_and_blocks_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir, ipc_file, _, _ = _setup_temp_state(tmp_path, monkeypatch)
    _make_pdf(out_dir / "Agrim_Kasaju_Resume.pdf", b"%PDF-1.4\n%FIXED\n%%EOF\n")
    _make_pdf(out_dir / "saved" / "NVIDIA_Agrim_Kasaju_Resume.pdf", b"%PDF-1.4\n%ARCHIVED\n%%EOF\n")

    ipc_file.write_text(
        json.dumps(
            {
                "version": 2,
                "stage": "review",
                "status": "pending",
                "job": {
                    "stage": "review",
                    "job_key": "nvidia_swe",
                    "company": "NVIDIA",
                    "resume_pdf": "output/saved/NVIDIA_Agrim_Kasaju_Resume.pdf",
                },
            }
        ),
        encoding="utf-8",
    )

    r1 = _invoke_get_raw("/api/job/pdf?file=output/Agrim_Kasaju_Resume.pdf")
    assert r1["status"] == 200
    assert r1["body"] == b"%PDF-1.4\n%FIXED\n%%EOF\n"

    r2 = _invoke_get_raw("/api/job/pdf?file=output/saved/NVIDIA_Agrim_Kasaju_Resume.pdf")
    assert r2["status"] == 200
    assert r2["body"] == b"%PDF-1.4\n%ARCHIVED\n%%EOF\n"

    r3 = _invoke_get_raw("/api/job/pdf?file=resume.pdf")
    assert r3["status"] == 200
    assert r3["body"] == b"%PDF-1.4\n%ARCHIVED\n%%EOF\n"

    r_bad = _invoke_get_raw("/api/job/pdf?file=../../etc/passwd")
    assert r_bad["status"] == 400
    assert "error" in r_bad["json"]
