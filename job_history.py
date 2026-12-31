"""
Job History Store & Management for Orion and ai_job_search.
Maintains persistent record of applied and skipped jobs, with automatic
migration from applied_jobs.json and PDF metadata detection.
"""

import fcntl
import json
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone

AI_JOB_SEARCH_APP_DIR = Path(os.getenv("AI_JOB_SEARCH_DIR", str(Path.home() / "Downloads" / "ai_job_search"))) / "ai_job_search"
HISTORY_FILE = AI_JOB_SEARCH_APP_DIR / "job_history.json"
LOCK_FILE = HISTORY_FILE.with_suffix(".lock")
APPLIED_FILE = AI_JOB_SEARCH_APP_DIR / "applied_jobs.json"
OUTPUT_DIR = AI_JOB_SEARCH_APP_DIR / "output"


@contextmanager
def _history_lock():
    """Exclusive file lock to prevent concurrent corruption of job_history.json."""
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def parse_key(k: str) -> tuple[str, str]:
    """Extracts company and role title from standard job key format."""
    parts = k.split("_", 1)
    comp = parts[0].capitalize() if parts else "Unknown"
    title = parts[1].replace("_", " ").title() if len(parts) > 1 else ""
    return comp, title


def _load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def _save_json(path: Path, data):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            json.dump(data, tmp_fh, indent=2)
            tmp_path = Path(tmp_fh.name)
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"[JobHistory] Error saving {path}: {e}")


def save_job_contacts(
    job_key: str,
    company_domain: str | None,
    contacts: list[dict],
    outreach_emails: list[dict] | None = None,
    outreach_schema_version: int = 2,
    preserve_cached_at: bool = False,
    location: str | None = None,
) -> dict | None:
    """Persist discovered contacts and emails on an existing job history entry."""
    clean_key = (job_key or "").strip().lower()
    if not clean_key:
        return None

    now_ts = int(time.time())
    with _history_lock():
        history = _load_json(HISTORY_FILE, [])
        target_entry = None
        for item in history:
            if (item.get("job_key") or "").strip().lower() == clean_key:
                target_entry = item
                break

        if not target_entry:
            return None

        target_entry["company_domain"] = company_domain
        if not preserve_cached_at or target_entry.get("outreach_cached_at") is None:
            target_entry["outreach_cached_at"] = now_ts
        target_entry["contacts"] = contacts
        target_entry["outreach_emails"] = outreach_emails or []
        target_entry["outreach_schema_version"] = int(outreach_schema_version)
        clean_loc = (location or "").strip()
        existing_loc = str(target_entry.get("location") or "").strip().lower()
        if clean_loc and existing_loc in {"", "n/a", "remote / specified", "anywhere", "all"}:
            target_entry["location"] = clean_loc
        _save_json(HISTORY_FILE, history)
        return target_entry


def record_job_history(job_data: dict, status: str = "applied") -> dict:
    """
    Records or updates a job in job_history.json and syncs with applied_jobs.json.
    status: 'applied' or 'skipped'
    """
    job_key = (job_data.get("job_key") or "").strip()
    company = (job_data.get("company") or "").strip()
    title = (job_data.get("title") or "").strip()
    location = (job_data.get("location") or "").strip()
    apply_url = (job_data.get("apply_url") or "").strip()
    team_keywords = [str(k).strip() for k in (job_data.get("team_keywords") or []) if str(k).strip()][:5]
    description_excerpt = (job_data.get("description_excerpt") or "").strip()[:500]

    if not job_key and company and title:
        job_key = f"{company}_{title}".replace(" ", "_").lower()

    if not job_key:
        return {}

    now_ts = int(time.time())
    iso_str = datetime.now(timezone.utc).isoformat()
    simplify_upload = job_data.get("simplify_upload")

    with _history_lock():
        history = _load_json(HISTORY_FILE, [])

        # Check if entry already exists
        entry = None
        for item in history:
            if item.get("job_key") == job_key:
                entry = item
                break

        if entry:
            entry["status"] = status
            entry["timestamp"] = now_ts
            entry["iso_date"] = iso_str
            if company:
                entry["company"] = company
            if title:
                entry["title"] = title
            if location:
                entry["location"] = location
            if apply_url and apply_url != "N/A":
                entry["apply_url"] = apply_url
            if team_keywords:
                entry["team_keywords"] = team_keywords
            if description_excerpt:
                entry["description_excerpt"] = description_excerpt
            if job_data.get("resume_pdf"):
                entry["resume_pdf"] = job_data["resume_pdf"]
            if job_data.get("cover_letter_pdf"):
                entry["cover_letter_pdf"] = job_data["cover_letter_pdf"]
            if job_data.get("combined_pdf"):
                entry["combined_pdf"] = job_data["combined_pdf"]
            if "saved_copy" in job_data:
                entry["saved_copy"] = bool(job_data["saved_copy"])
            if job_data.get("stage"):
                entry["stage"] = job_data["stage"]
            if isinstance(simplify_upload, dict) and simplify_upload:
                entry["simplify_upload"] = simplify_upload
        else:
            entry = {
                "job_key": job_key,
                "company": company or parse_key(job_key)[0],
                "title": title or parse_key(job_key)[1],
                "location": location,
                "apply_url": apply_url if apply_url != "N/A" else "",
                "status": status,
                "timestamp": now_ts,
                "iso_date": iso_str,
                "stage": job_data.get("stage", ""),
                "resume_pdf": job_data.get("resume_pdf") or job_data.get("cv_pdf"),
                "cover_letter_pdf": job_data.get("cover_letter_pdf") or job_data.get("cl_pdf"),
                "combined_pdf": job_data.get("combined_pdf"),
            }
            if job_data.get("saved_copy"):
                entry["saved_copy"] = True
            if team_keywords:
                entry["team_keywords"] = team_keywords
            if description_excerpt:
                entry["description_excerpt"] = description_excerpt
            if isinstance(simplify_upload, dict) and simplify_upload:
                entry["simplify_upload"] = simplify_upload
            history.insert(0, entry)

        _save_json(HISTORY_FILE, history)

        # Sync into applied_jobs.json so scraper won't re-prompt
        applied_list = _load_json(APPLIED_FILE, [])
        normalized_keys = set()
        for k in applied_list:
            k_str = k if isinstance(k, str) else k.get("job_key")
            if k_str:
                normalized_keys.add(k_str)

        if job_key not in normalized_keys:
            applied_list.append(job_key)
            _save_json(APPLIED_FILE, applied_list)

        return entry


def update_simplify_upload_status(job_key: str, upload_result: dict) -> dict | None:
    """Persist Simplify upload outcome metadata onto an existing job history entry."""
    clean_key = (job_key or "").strip().lower()
    if not clean_key or not isinstance(upload_result, dict):
        return None

    with _history_lock():
        history = _load_json(HISTORY_FILE, [])
        for item in history:
            if (item.get("job_key") or "").strip().lower() == clean_key:
                item["simplify_upload"] = upload_result
                _save_json(HISTORY_FILE, history)
                return item
    return None


def update_job_history_pdfs(job_key: str, pdf_updates: dict) -> dict | None:
    """Update PDF paths and saved_copy flag on an existing job history entry."""
    clean_key = (job_key or "").strip().lower()
    if not clean_key or not isinstance(pdf_updates, dict):
        return None

    with _history_lock():
        history = _load_json(HISTORY_FILE, [])
        for item in history:
            if (item.get("job_key") or "").strip().lower() == clean_key:
                for field in ("resume_pdf", "cover_letter_pdf", "combined_pdf"):
                    if pdf_updates.get(field):
                        item[field] = pdf_updates[field]
                if "saved_copy" in pdf_updates:
                    item["saved_copy"] = bool(pdf_updates["saved_copy"])
                _save_json(HISTORY_FILE, history)
                return item
    return None


def remove_from_job_history(job_key: str) -> bool:
    """
    Removes an item from both job_history.json and applied_jobs.json,
    unlocking it for future reapplication.
    """
    if not job_key:
        return False

    clean_target = job_key.strip().lower()

    with _history_lock():
        # 1. Remove from job_history.json
        history = _load_json(HISTORY_FILE, [])
        orig_len = len(history)
        history = [item for item in history if item.get("job_key", "").strip().lower() != clean_target]
        if len(history) != orig_len:
            _save_json(HISTORY_FILE, history)

        # 2. Remove from applied_jobs.json
        applied_list = _load_json(APPLIED_FILE, [])
        new_applied = []
        for k in applied_list:
            k_str = (k if isinstance(k, str) else k.get("job_key", "")).strip().lower()
            if k_str and k_str != clean_target:
                new_applied.append(k)

        if len(new_applied) != len(applied_list):
            _save_json(APPLIED_FILE, new_applied)

    return True


def _resume_pdf_exists(resume_pdf: str | None) -> bool:
    """Return True if `resume_pdf` resolves to a readable file inside `OUTPUT_DIR`."""
    raw = (resume_pdf or "").strip()
    if not raw or not OUTPUT_DIR.is_dir():
        return False
    raw_path = Path(raw)
    if ".." in raw_path.parts:
        return False
    output_dir = OUTPUT_DIR.resolve()
    candidates = []
    if raw_path.is_absolute():
        resolved_abs = raw_path.resolve()
        if resolved_abs.is_relative_to(output_dir):
            candidates.append(resolved_abs)
        else:
            return False
    else:
        rel_cand = (OUTPUT_DIR.parent / raw_path).resolve()
        if rel_cand.is_relative_to(output_dir):
            candidates.append(rel_cand)
        name_cand = (output_dir / raw_path.name).resolve()
        if name_cand.is_relative_to(output_dir) and name_cand not in candidates:
            candidates.append(name_cand)
    for cand in candidates:
        if cand.is_file():
            return True
    target_norm = raw_path.name.lower().replace(" ", "_")
    if not target_norm.endswith(".pdf"):
        target_norm += ".pdf"
    for entry in output_dir.iterdir():
        if entry.is_file() and entry.name.lower().replace(" ", "_") == target_norm:
            if entry.resolve().is_relative_to(output_dir):
                return True
    return False


def get_job_history() -> dict:
    """
    Returns {'applied': [...], 'skipped': [...]}, sorted with most recent first.
    Performs auto-seeding of any legacy entries from applied_jobs.json.
    """
    history = _load_json(HISTORY_FILE, [])
    applied_keys = _load_json(APPLIED_FILE, [])

    known_keys = {item.get("job_key") for item in history if item.get("job_key")}
    dirty = False

    for k in applied_keys:
        key_str = k if isinstance(k, str) else k.get("job_key")
        if not key_str or key_str in known_keys:
            continue

        comp, title = parse_key(key_str)
        mtime = time.time()
        res_pdf = None
        cl_pdf = None
        comb_pdf = None

        safe_comp = "".join(x for x in comp if x.isalnum() or x in " _-").replace(" ", "_").lower()
        raw_comp = comp.lower()

        if OUTPUT_DIR.exists():
            for p in OUTPUT_DIR.iterdir():
                p_lower = p.name.lower()
                if p_lower.startswith(safe_comp) or p_lower.startswith(raw_comp):
                    if "resume" in p_lower and p.suffix.lower() == ".pdf":
                        res_pdf = f"output/{p.name}"
                        mtime = min(mtime, p.stat().st_mtime)
                    elif "cover_letter" in p_lower and p.suffix.lower() == ".pdf":
                        cl_pdf = f"output/{p.name}"
                    elif "combined" in p_lower and p.suffix.lower() == ".pdf":
                        comb_pdf = f"output/{p.name}"

        entry = {
            "job_key": key_str,
            "company": comp,
            "title": title,
            "apply_url": "",
            "status": "applied",
            "timestamp": int(mtime),
            "iso_date": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
            "resume_pdf": res_pdf,
            "cover_letter_pdf": cl_pdf,
            "combined_pdf": comb_pdf,
        }
        history.append(entry)
        known_keys.add(key_str)
        dirty = True

    if dirty:
        _save_json(HISTORY_FILE, history)

    applied = [
        {**h, "resume_exists": _resume_pdf_exists(h.get("resume_pdf") or h.get("cv_pdf"))}
        for h in history
        if h.get("status") == "applied"
    ]
    skipped = [
        {**h, "resume_exists": _resume_pdf_exists(h.get("resume_pdf") or h.get("cv_pdf"))}
        for h in history
        if h.get("status") == "skipped"
    ]

    applied.sort(key=lambda x: x.get("timestamp", 0), reverse=True)
    skipped.sort(key=lambda x: x.get("timestamp", 0), reverse=True)

    return {"applied": applied, "skipped": skipped}
