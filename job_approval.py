"""
Shared Stage 2 tailored job approval finalizer and Simplify resume sync helpers.

Used by both Orion Companion Dashboard (orion_dashboard.py) and voice approval (main.py)
so tailored resume upload -> browser open -> history persistence -> bridge resolution
executes consistently without duplication.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Any

from job_bridge import bridge
from job_history import (
    get_job_history,
    record_job_history,
    update_job_history_pdfs,
    update_simplify_upload_status,
)

AI_JOB_SEARCH_APP_DIR = Path(os.getenv("AI_JOB_SEARCH_DIR", str(Path.home() / "Downloads" / "ai_job_search"))) / "ai_job_search"
AI_JOB_SEARCH_OUTPUT_DIR = AI_JOB_SEARCH_APP_DIR / "output"
_UPLOADER_PATH = AI_JOB_SEARCH_APP_DIR / "framework" / "simplify_uploader.py"


def _load_simplify_uploader():
    mod_name = "simplify_uploader"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, str(_UPLOADER_PATH))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load simplify_uploader from {_UPLOADER_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_su = _load_simplify_uploader()
SimplifyUploadResult = _su.SimplifyUploadResult
get_upload_filename = _su.get_upload_filename
interactive_login = _su.interactive_login
is_auto_upload_enabled = _su.is_auto_upload_enabled
is_session_configured = _su.is_session_configured
resolve_resume_pdf = _su.resolve_resume_pdf
upload_resume_to_simplify = _su.upload_resume_to_simplify

_LOGIN_LOCK = threading.Lock()
_LOGIN_IN_PROGRESS = False
_LAST_LOGIN_ERROR = ""
_LOGIN_STARTUP_GRACE_SEC = 1.0


def _format_approval_message(upload_result: SimplifyUploadResult) -> str:
    if upload_result.ok:
        return f"Uploaded {upload_result.uploaded_filename} to Simplify & opened job posting."
    if upload_result.status == "auth_required":
        return "Simplify session expired — opened job posting & PDF folder. Click 'Connect Simplify' to sign in."
    if upload_result.status == "challenge_blocked":
        return "Simplify requested human verification — opened job posting & PDF folder as fallback."
    if upload_result.status == "disabled":
        return "Job approved and opened on desktop (Simplify auto-upload disabled)."
    if upload_result.status == "missing_file":
        return "Tailored resume PDF was not found — opened job posting & PDF folder."
    return f"Simplify upload failed ({upload_result.status}) — opened job posting & PDF folder as fallback."


def finalize_tailored_approval(
    job: dict[str, Any],
    *,
    open_desktop: bool = True,
    bridge_obj: Any = None,
) -> dict[str, Any]:
    """
    Execute Stage 2 tailored application approval:
      1. Synchronously upload the tailored resume PDF to Simplify (fail-open, bounded 20s).
      2. Open the job posting in the desktop browser and open output/ on desktop.
      3. Record the job as 'applied' in job_history.json with simplify_upload metadata.
      4. Resolve the Stage 2 approval in the IPC bridge.
    """
    active_bridge = bridge_obj or bridge
    stage = (job.get("stage") or "review").strip().lower()
    if stage == "screen":
        active_bridge.resolve_approval(True)
        return {
            "status": "resolved",
            "approved": True,
            "message": "Proceeding to scrape and tailor application.",
        }

    # 1. Synchronous upload-before-open (strictly Stage 2 tailored review only)
    resume_pdf = resolve_resume_pdf(job, repo_app_dir=AI_JOB_SEARCH_APP_DIR)
    if resume_pdf is None:
        upload_result = SimplifyUploadResult(
            status="missing_file",
            ok=False,
            source_pdf=str(job.get("resume_pdf") or job.get("cv_pdf") or ""),
            uploaded_filename=get_upload_filename(),
            message="Tailored resume PDF not found inside output directory.",
        )
    else:
        try:
            upload_result = upload_resume_to_simplify(resume_pdf)
        except Exception as exc:
            upload_result = SimplifyUploadResult(
                status="failed",
                ok=False,
                source_pdf=str(resume_pdf),
                uploaded_filename=get_upload_filename(),
                message=f"Unexpected Simplify upload error: {str(exc)[:180]}",
            )

    # 2. Open posting & PDF output directory AFTER upload attempt settles
    apply_url = (job.get("apply_url") or "").strip()
    if not apply_url or apply_url == "N/A":
        query = f"{job.get('company', '')} {job.get('title', '')} careers application"
        apply_url = f"https://duckduckgo.com/?q={query.replace(' ', '+')}"

    if open_desktop:
        webbrowser.open(apply_url)
        output_dir = os.path.abspath(str(AI_JOB_SEARCH_OUTPUT_DIR))
        if os.path.exists(output_dir):
            subprocess.Popen(["xdg-open", output_dir])

    # 3. Record persistent applied history with simplify_upload outcome
    upload_dict = upload_result.to_dict()
    record_job_history({**job, "simplify_upload": upload_dict}, "applied")

    # 4. Signal Stage 2 completion to headless worker / CLI
    active_bridge.resolve_approval(True)

    return {
        "status": "resolved",
        "approved": True,
        "message": _format_approval_message(upload_result),
        "simplify_upload": upload_dict,
    }


def _resolve_output_pdf_for_archive(raw: str, base_dir: Path) -> Path | None:
    """Resolve an existing PDF strictly inside `base_dir`, rejecting path traversal."""
    clean = (raw or "").strip()
    if not clean:
        return None
    raw_path = Path(clean)
    if ".." in raw_path.parts:
        return None

    candidates: list[Path] = []
    if raw_path.is_absolute():
        resolved_abs = raw_path.resolve()
        if resolved_abs.is_relative_to(base_dir):
            candidates.append(resolved_abs)
        else:
            return None
    else:
        rel_parts = raw_path.parts[1:] if raw_path.parts and raw_path.parts[0].lower() == "output" else raw_path.parts
        if rel_parts:
            rel_cand = (base_dir / Path(*rel_parts)).resolve()
            if rel_cand.is_relative_to(base_dir):
                candidates.append(rel_cand)
        name_cand = (base_dir / raw_path.name).resolve()
        if name_cand.is_relative_to(base_dir) and name_cand not in candidates:
            candidates.append(name_cand)

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def archive_job_pdfs(
    job: dict[str, Any],
    *,
    output_dir: Path | None = None,
    bridge_obj: Any = None,
) -> tuple[int, dict[str, Any]]:
    """
    Copy the current Stage 2 application PDFs to `output/saved/<Company>_Agrim_Kasaju_*.pdf`
    and update both pending IPC metadata and any matching `job_history.json` entry.
    """
    if not isinstance(job, dict):
        return 400, {"error": "Invalid job payload."}

    base_dir = (output_dir or AI_JOB_SEARCH_OUTPUT_DIR).resolve()
    saved_dir = (base_dir / "saved").resolve()
    if not saved_dir.is_relative_to(base_dir):
        return 400, {"error": "Invalid archive directory."}

    raw_company = (job.get("company") or "Application").strip()
    safe_company = "".join(x for x in raw_company if x.isalnum() or x in " _-").strip().replace(" ", "_")
    if not safe_company:
        safe_company = "Application"

    doc_specs = [
        (
            job.get("resume_pdf") or job.get("cv_pdf") or "output/Agrim_Kasaju_Resume.pdf",
            f"{safe_company}_Agrim_Kasaju_Resume.pdf",
            ("resume_pdf", "cv_pdf"),
        ),
        (
            job.get("cover_letter_pdf") or job.get("cl_pdf") or "output/Agrim_Kasaju_Cover_Letter.pdf",
            f"{safe_company}_Agrim_Kasaju_Cover_Letter.pdf",
            ("cover_letter_pdf", "cl_pdf"),
        ),
        (
            job.get("combined_pdf") or "output/Agrim_Kasaju_Combined.pdf",
            f"{safe_company}_Agrim_Kasaju_Combined.pdf",
            ("combined_pdf",),
        ),
    ]

    resolved_docs: list[tuple[Path, str, tuple[str, ...]]] = []
    for raw_src, dest_name, fields in doc_specs:
        src_path = _resolve_output_pdf_for_archive(str(raw_src), base_dir)
        if src_path is not None:
            resolved_docs.append((src_path, dest_name, fields))

    if not resolved_docs:
        return 404, {"error": "No generated PDFs found to save."}

    saved_dir.mkdir(parents=True, exist_ok=True)
    updates: dict[str, Any] = {}
    for src_path, dest_name, fields in resolved_docs:
        dest_path = (saved_dir / dest_name).resolve()
        if not dest_path.is_relative_to(base_dir):
            continue
        if src_path.resolve() != dest_path:
            shutil.copy2(src_path, dest_path)
        rel_saved = f"output/saved/{dest_name}"
        for field in fields:
            updates[field] = rel_saved

    updates["saved_copy"] = True

    active_bridge = bridge_obj or bridge
    if hasattr(active_bridge, "update_pending_job_pdfs"):
        active_bridge.update_pending_job_pdfs(updates)

    job_key = (job.get("job_key") or "").strip()
    if job_key:
        update_job_history_pdfs(job_key, updates)

    return 200, {
        "status": "saved",
        "saved_copy": True,
        "files": updates,
        "message": f"Saved copy for {raw_company or safe_company} to output/saved/.",
    }


def get_simplify_status() -> dict[str, Any]:
    """Return current Simplify persistent session configuration status."""
    with _LOGIN_LOCK:
        login_active = _LOGIN_IN_PROGRESS
        last_error = _LAST_LOGIN_ERROR
    return {
        "configured": is_session_configured(),
        "auto_upload": is_auto_upload_enabled(),
        "upload_filename": get_upload_filename(),
        "login_in_progress": login_active,
        "last_error": last_error or None,
    }


def start_simplify_login_async() -> tuple[bool, int, dict[str, Any]]:
    """Start interactive visible Chromium login on desktop in a guarded background thread."""
    global _LOGIN_IN_PROGRESS, _LAST_LOGIN_ERROR
    with _LOGIN_LOCK:
        if _LOGIN_IN_PROGRESS:
            return (
                False,
                409,
                {
                    "ok": False,
                    "error": "Simplify login window is already open.",
                    "login_in_progress": True,
                },
            )
        _LOGIN_IN_PROGRESS = True
        _LAST_LOGIN_ERROR = ""

    worker_state: dict[str, Any] = {"error": "", "result": None}

    def _worker() -> None:
        global _LOGIN_IN_PROGRESS, _LAST_LOGIN_ERROR
        try:
            res = interactive_login(timeout_sec=300.0)
            worker_state["result"] = res
            if isinstance(res, dict) and not res.get("ok"):
                err_msg = str(res.get("message") or "Simplify login did not complete.")
                worker_state["error"] = err_msg
                with _LOGIN_LOCK:
                    _LAST_LOGIN_ERROR = err_msg
        except Exception as exc:
            err_msg = str(exc) or type(exc).__name__
            worker_state["error"] = err_msg
            with _LOGIN_LOCK:
                _LAST_LOGIN_ERROR = err_msg
            print(f"[SimplifyLogin] Error during interactive login: {exc}")
        finally:
            with _LOGIN_LOCK:
                _LOGIN_IN_PROGRESS = False

    thread = threading.Thread(target=_worker, name="simplify-login", daemon=True)
    thread.start()
    thread.join(timeout=_LOGIN_STARTUP_GRACE_SEC)

    if not thread.is_alive():
        err_msg = worker_state["error"]
        if err_msg:
            return (
                False,
                500,
                {
                    "ok": False,
                    "error": f"Failed to open Simplify sign-in window: {err_msg}",
                    "login_in_progress": False,
                },
            )
        res_dict = worker_state["result"] if isinstance(worker_state["result"], dict) else {}
        return (
            True,
            200,
            {
                "ok": True,
                "status": "login_finished",
                "login_in_progress": False,
                "message": res_dict.get("message") or "Simplify login finished.",
            },
        )

    return (
        True,
        200,
        {
            "ok": True,
            "status": "login_started",
            "login_in_progress": True,
            "message": "Opened Simplify sign-in window on desktop. Sign in and wait for confirmation.",
        },
    )


def retry_simplify_upload(job_key: str = "", resume_pdf: str = "") -> tuple[int, dict[str, Any]]:
    """Manually retry uploading a tailored resume PDF to Simplify and update history."""
    clean_key = (job_key or "").strip()
    raw_pdf = (resume_pdf or "").strip()

    if clean_key and not raw_pdf:
        history = get_job_history()
        for item in history.get("applied", []):
            if (item.get("job_key") or "").strip().lower() == clean_key.lower():
                raw_pdf = (item.get("resume_pdf") or item.get("cv_pdf") or "").strip()
                break

    if not raw_pdf:
        return (
            400,
            {
                "ok": False,
                "error": "Missing tailored resume PDF for this job.",
            },
        )

    resolved_pdf = resolve_resume_pdf({"resume_pdf": raw_pdf}, repo_app_dir=AI_JOB_SEARCH_APP_DIR)
    if resolved_pdf is None:
        return (
            404,
            {
                "ok": False,
                "error": f"Resume PDF not found or outside output directory: {raw_pdf}",
            },
        )

    res = upload_resume_to_simplify(resolved_pdf, force=True)
    res_dict = res.to_dict()
    if clean_key:
        update_simplify_upload_status(clean_key, res_dict)

    return (
        200,
        {
            "ok": res.ok,
            "simplify_upload": res_dict,
            "message": res.message,
        },
    )
