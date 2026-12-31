# dashboard_assistant.py
"""
Guided conversational assistant engine for the Orion Companion Dashboard.
Routes natural-language queries and UI quick-reply actions to Anubis's
flight finder, flight tracker, live weather, and web search capabilities.
"""

from __future__ import annotations

import calendar
import difflib
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from actions.flight_discounts import (
    format_discounts_spoken,
    is_safe_discount_url,
    match_flight_discounts,
)
from actions.flight_finder import (
    DEFAULT_CURRENCY,
    _MONTH_MAP,
    _build_google_flights_url,
    _normalize_location,
    _parse_date,
    _parse_month_bounds,
    _parse_trip_days,
    _resolve_search_window,
    flight_finder_structured,
)
from actions.flight_providers import FlightQuotaExceededError, get_flight_quota_status
from actions.flight_tracker import (
    add_flight_tracker,
    cancel_flight_tracker,
    cancel_flight_tracker_by_id,
    get_active_trackers,
    list_flight_trackers_structured,
    poll_all_active_trackers,
    poll_tracker,
)
from actions.stock_actions import fetch_stock_analysis_data, get_stock_analysis
from actions.web_search import _ddg_search, _format_ddg
from config import get_travel_prefs
from core.noiro_tools import (
    _build_scraped_link_item,
    _build_stock_links,
    _format_scrape_payload,
    _format_search_payload,
    _format_stock_payload,
    build_tool_history_digest,
    clean_link_search_query,
    extract_links_from_search_results,
    extract_noiro_scrape_url,
    extract_noiro_search_query,
    extract_noiro_stock_symbol,
    match_recent_link,
    rank_links_for_reply,
    resolve_noiro_tool_context,
    scrape_webpage,
    should_clear_recent_links,
    wants_browser_open,
    wants_direct_link,
)
from noiro_client import NoiroOfflineError, detect_persona_switch, noiro_client
from or_client import FALLBACK_MODEL, client

BASE_DIR = Path(__file__).resolve().parent
POLL_STATE_FILE = BASE_DIR / "data" / "flight_poll_state.json"

MAX_SESSIONS = 32
SESSION_TTL_SEC = 3600
MAX_HISTORY_TURNS = 16
MAX_TASKS = 24
TASK_TTL_SEC = 900
MAX_MESSAGE_LEN = 1000

_FLIGHT_OP_LOCK = threading.Lock()


def get_poll_status() -> dict[str, Any]:
    """Reads flight poller daemon schedule and last poll state."""
    state: dict[str, Any] = {
        "date": "",
        "completed_slots": [],
        "last_poll_timestamp": None,
        "quota_paused": False,
        "quota_pause_reason": None,
    }
    if POLL_STATE_FILE.exists():
        try:
            import json
            raw = json.loads(POLL_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state.update(raw)
        except Exception:
            pass
    state["schedule"] = ["17:00", "20:30"]
    quota = get_flight_quota_status()
    state["quota"] = quota
    if isinstance(quota, dict) and not state.get("quota_paused"):
        poll_rem = quota.get("poll_remaining")
        poll_exhausted = poll_rem is not None and int(poll_rem) <= 0
        if quota.get("exhausted") or quota.get("poll_paused") or poll_exhausted:
            state["quota_paused"] = True
            state["quota_pause_reason"] = (
                state.get("quota_pause_reason")
                or quota.get("last_error")
                or "Monthly SerpApi poll quota reached"
            )
    return state


def is_safe_google_flights_url(url: str | None) -> bool:
    """Validates that an external flight booking URL uses HTTPS on Google Flights."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        return (
            parsed.scheme == "https"
            and parsed.netloc.lower() in {"www.google.com", "www.google.ca", "google.com", "google.ca"}
            and parsed.path.startswith("/travel/flights")
        )
    except Exception:
        return False


def extract_weather_city(query: str) -> str | None:
    """Extracts a city name from natural weather queries, if present."""
    clean_q = (query or "").strip().rstrip("?.! ")
    if not clean_q:
        return None
    for pat in [
        r"(?:weather\s+(?:in|for|at|like in)?\s*|what(?:'s| is| how's| how is)\s+(?:the\s+)?weather\s+(?:in|for|at|like in)?\s*)(.+)",
        r"(.+?)\s+weather",
    ]:
        m = re.search(pat, clean_q, re.I)
        if m:
            raw_city = m.group(1).strip()
            cleaned = re.sub(
                r"\b(today|now|currently|right now|outside|this week|tomorrow|like)\b",
                "",
                raw_city,
                flags=re.I,
            ).strip("?.! ,")
            if cleaned:
                return cleaned
    return None


def fetch_live_weather(city: str) -> str | None:
    """Fetches zero-token live weather text from wttr.in."""
    try:
        w_url = (
            f"https://wttr.in/{urllib.parse.quote(city)}"
            "?format=%l:+%C,+%t+(Feels+like+%f),+Wind:+%w,+Humidity:+%h"
        )
        w_req = urllib.request.Request(w_url, headers={"User-Agent": "curl/8.0"})
        with urllib.request.urlopen(w_req, timeout=4) as w_res:
            w_text = w_res.read().decode("utf-8").strip()
            if w_text and "Unknown location" not in w_text:
                return f"🌤️ Live Weather for {city.title()}:\n{w_text}"
    except Exception:
        pass
    return None


def get_capabilities() -> list[dict[str, Any]]:
    """Returns curated capability categories and clickable prompts for Orion Dashboard."""
    return [
        {
            "id": "flight_search",
            "title": "Flight Search",
            "description": "Live Google Flights fares, flexible month scans, baggage filters, and booking links.",
            "items": [
                {
                    "label": "Cheapest Ottawa → Dubai (this month, 2 wks)",
                    "message": "Find the cheapest trip from Ottawa to Dubai this month for 2 weeks",
                },
                {
                    "label": "Guided flight search",
                    "action": {"type": "start_flow", "payload": {"intent": "flight_search"}},
                },
                {
                    "label": "One-way Ottawa → London next month",
                    "message": "Find one-way flights from Ottawa to London next month",
                },
                {
                    "label": "Show my last flight search",
                    "action": {"type": "show_last_search", "payload": {}},
                },
            ],
        },
        {
            "id": "flight_tracker",
            "title": "Flight Price Tracker",
            "description": "Monitor routes for price drops, view saved trackers, or poll fares on demand.",
            "items": [
                {
                    "label": "Track a flight route",
                    "action": {"type": "start_flow", "payload": {"intent": "flight_track_add"}},
                },
                {
                    "label": "List my active trackers",
                    "action": {"type": "list_trackers", "payload": {}},
                },
                {
                    "label": "Poll tracked prices now",
                    "action": {"type": "poll_trackers", "payload": {}},
                },
                {
                    "label": "Stop tracking a flight",
                    "action": {"type": "start_flow", "payload": {"intent": "flight_track_cancel"}},
                },
            ],
        },
        {
            "id": "weather",
            "title": "Live Weather",
            "description": "Instant live conditions for any city.",
            "items": [
                {
                    "label": "Weather in Ottawa",
                    "message": "What's the weather in Ottawa?",
                },
            ],
        },
        {
            "id": "web",
            "title": "Web Intelligence",
            "description": "Real-time web lookup and concise synthesis.",
            "items": [
                {
                    "label": "Search the web...",
                    "prefill": "Search the web for ",
                },
            ],
        },
    ]


def get_capabilities_payload() -> dict[str, Any]:
    """Returns capabilities plus current active tracker count, poller state, and Noiro health."""
    active = get_active_trackers()
    return {
        "groups": get_capabilities(),
        "active_trackers_count": len(active),
        "poll_status": get_poll_status(),
        "noiro_status": noiro_client.check_health(timeout=1.0),
    }


def _starter_chips() -> list[dict[str, Any]]:
    return [
        {"label": "Guided flight search", "action": {"type": "start_flow", "payload": {"intent": "flight_search"}}},
        {"label": "Track a flight", "action": {"type": "start_flow", "payload": {"intent": "flight_track_add"}}},
        {"label": "List active trackers", "action": {"type": "list_trackers", "payload": {}}},
        {"label": "Weather in Ottawa", "message": "What's the weather in Ottawa?"},
    ]


class SessionManager:
    """Thread-safe bounded in-memory store for multi-turn dashboard chat sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict[str, Any]] = {}

    def _prune_locked(self, now_ts: float) -> None:
        expired = [sid for sid, s in self._sessions.items() if now_ts - s["updated_at"] > SESSION_TTL_SEC]
        for sid in expired:
            self._sessions.pop(sid, None)
        while len(self._sessions) > MAX_SESSIONS:
            oldest_sid = min(self._sessions.items(), key=lambda kv: kv[1]["updated_at"])[0]
            self._sessions.pop(oldest_sid, None)

    def get_or_create(self, session_id: str) -> dict[str, Any]:
        sid = (session_id or "default").strip()[:64] or "default"
        now_ts = time.time()
        with self._lock:
            self._prune_locked(now_ts)
            if sid not in self._sessions:
                self._sessions[sid] = {
                    "session_id": sid,
                    "updated_at": now_ts,
                    "persona": "orion",
                    "history": [],
                    "noiro_history": [],
                    "orion_recent_links": [],
                    "noiro_recent_links": [],
                    "pending_flow": None,
                    "last_flight_context": None,
                }
            sess = self._sessions[sid]
            sess["updated_at"] = now_ts
            return sess

    def get_persona(self, session_id: str) -> str:
        with self._lock:
            sess = self._sessions.get(session_id)
            return str((sess or {}).get("persona") or "orion")

    def set_persona(self, session_id: str, persona: str) -> str:
        target = "noiro" if str(persona).strip().lower() == "noiro" else "orion"
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess:
                sess["updated_at"] = time.time()
                sess["persona"] = target
                if target == "noiro":
                    sess["pending_flow"] = None
        return target

    def append_turn(self, session_id: str, role: str, text: str) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if not sess:
                return
            sess["updated_at"] = time.time()
            sess["history"].append({"role": role, "text": text[:600]})
            if len(sess["history"]) > MAX_HISTORY_TURNS:
                sess["history"] = sess["history"][-MAX_HISTORY_TURNS:]

    def append_noiro_turn(self, session_id: str, role: str, text: str) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if not sess:
                return
            sess["updated_at"] = time.time()
            sess["noiro_history"].append({"role": role, "content": text[:1600]})
            if len(sess["noiro_history"]) > MAX_HISTORY_TURNS:
                sess["noiro_history"] = sess["noiro_history"][-MAX_HISTORY_TURNS:]

    def set_pending_flow(self, session_id: str, flow: dict[str, Any] | None) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess:
                sess["updated_at"] = time.time()
                sess["pending_flow"] = flow

    def set_last_flight_context(self, session_id: str, ctx: dict[str, Any] | None) -> None:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess:
                sess["updated_at"] = time.time()
                sess["last_flight_context"] = ctx

    def get_recent_links(self, session_id: str, persona: str = "orion") -> list[dict[str, str]]:
        key = "noiro_recent_links" if persona == "noiro" else "orion_recent_links"
        with self._lock:
            sess = self._sessions.get(session_id)
            if not sess:
                return []
            return list(sess.get(key) or [])

    def set_recent_links(
        self, session_id: str, persona: str, links: list[dict[str, str]]
    ) -> None:
        key = "noiro_recent_links" if persona == "noiro" else "orion_recent_links"
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess:
                sess["updated_at"] = time.time()
                sess[key] = list(links[:6])

    def reset(self, session_id: str) -> None:
        sid = (session_id or "default").strip()[:64] or "default"
        with self._lock:
            self._sessions.pop(sid, None)


class FlightTaskManager:
    """Serializes async headless Playwright operations and tracks progress messages."""

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions
        self._lock = threading.Lock()
        self._tasks: dict[str, dict[str, Any]] = {}

    def _prune_locked(self, now_ts: float) -> None:
        expired = [tid for tid, t in self._tasks.items() if now_ts - t["created_at"] > TASK_TTL_SEC]
        for tid in expired:
            self._tasks.pop(tid, None)
        while len(self._tasks) > MAX_TASKS:
            oldest_tid = min(self._tasks.items(), key=lambda kv: kv[1]["created_at"])[0]
            self._tasks.pop(oldest_tid, None)

    def start_task(
        self,
        session_id: str,
        initial_progress: str,
        runner_fn: Callable[[Callable[[str], None]], dict[str, Any]],
    ) -> str:
        task_id = f"task_{uuid.uuid4().hex[:10]}"
        now_ts = time.time()
        with self._lock:
            self._prune_locked(now_ts)
            self._tasks[task_id] = {
                "task_id": task_id,
                "session_id": session_id,
                "status": "running",
                "created_at": now_ts,
                "latest_progress": initial_progress,
                "progress_log": [initial_progress],
                "result": None,
                "error": None,
            }

        def _emit(msg: str) -> None:
            clean = (msg or "").strip()
            if not clean:
                return
            with self._lock:
                task = self._tasks.get(task_id)
                if task:
                    task["latest_progress"] = clean
                    if not task["progress_log"] or task["progress_log"][-1] != clean:
                        task["progress_log"].append(clean)
                        if len(task["progress_log"]) > 25:
                            task["progress_log"] = task["progress_log"][-25:]

        def _worker() -> None:
            acquired_immediately = _FLIGHT_OP_LOCK.acquire(blocking=False)
            if not acquired_immediately:
                _emit("Waiting for the current flight scan to finish...")
                _FLIGHT_OP_LOCK.acquire()
            try:
                payload = runner_fn(_emit)
                with self._lock:
                    task = self._tasks.get(task_id)
                    if task:
                        task["status"] = "completed"
                        task["result"] = payload
                        if payload.get("message"):
                            self._sessions.append_turn(session_id, "assistant", payload["message"])
            except Exception as exc:
                err_msg = f"Flight operation failed: {exc}"
                with self._lock:
                    task = self._tasks.get(task_id)
                    if task:
                        task["status"] = "error"
                        task["error"] = err_msg
                        task["result"] = {
                            "status": "error",
                            "assistant_state": "error",
                            "message": err_msg,
                            "followups": _starter_chips(),
                        }
            finally:
                _FLIGHT_OP_LOCK.release()

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return task_id

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        tid = (task_id or "").strip()
        if not tid:
            return None
        with self._lock:
            task = self._tasks.get(tid)
            if not task:
                return None
            return {
                "task_id": task["task_id"],
                "status": task["status"],
                "latest_progress": task["latest_progress"],
                "progress_log": list(task["progress_log"]),
                "elapsed_sec": round(max(0.0, time.time() - task["created_at"]), 1),
                "result": task["result"],
                "error": task["error"],
            }


_SESSIONS = SessionManager()
_TASKS = FlightTaskManager(_SESSIONS)


def _add_months(dt: datetime, months: int) -> datetime:
    m0 = dt.month - 1 + months
    year = dt.year + m0 // 12
    month = (m0 % 12) + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])
    return dt.replace(year=year, month=month, day=day)


_CANONICAL_MONTHS: tuple[str, ...] = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)

_NON_MONTH_TOKENS: frozenset[str] = frozenset({
    "flight", "flights", "month", "months", "around", "middle", "beginning",
    "travel", "search", "return", "returning", "departing", "tracking",
    "tracker", "cheapest", "tickets", "ticket", "carry", "checked", "student",
    "coupon", "coupons", "airline", "airlines", "ottawa", "calgary", "dubai",
    "london", "nepal", "india", "toronto", "montreal", "canada", "between",
})


def _normalize_preferred_window(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return None
    if cleaned in ("beginning", "early", "start", "first"):
        return "beginning"
    if cleaned in ("mid", "middle"):
        return "mid"
    if cleaned in ("end", "late", "last"):
        return "end"
    return None


def _extract_preferred_window_from_text(text: str | None) -> str | None:
    if not text or not isinstance(text, str):
        return None
    low = text.lower()
    if re.search(
        r"\b(?:beginning\s+of|start\s+of|early\s+(?:in|this|next|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|first\s+week)\b",
        low,
    ):
        return "beginning"
    if re.search(r"\b(?:mid(?:dle)?(?:\s+of)?(?:\s+|-|$)|mid[- ]?month)\b", low):
        return "mid"
    if re.search(
        r"\b(?:near\s+(?:the\s+)?end|at\s+(?:the\s+)?end|end\s+of|late\s+(?:in|this|next|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|last\s+week)\b",
        low,
    ):
        return "end"
    return None


def _canonicalize_typo_months(lower_text: str) -> str:
    """Normalizes common month misspellings (e.g., 'septemeber' -> 'september')."""
    if not lower_text:
        return ""

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok in _MONTH_MAP or tok in _NON_MONTH_TOKENS or len(tok) < 5:
            return tok
        candidates = [
            m for m in _CANONICAL_MONTHS
            if len(m) >= 5 and m[0] == tok[0] and abs(len(m) - len(tok)) <= 2
        ]
        hits = difflib.get_close_matches(tok, candidates, n=1, cutoff=0.82)
        return hits[0] if hits else tok

    return re.sub(r"\b[a-z]+\b", _replace, lower_text)


def _parse_route_text(text: str) -> tuple[str | None, str | None]:
    """Extracts (origin, destination) from phrases like 'from Ottawa to Dubai' or 'YOW -> DXB'."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    if not cleaned:
        return None, None

    stop_tail = (
        r"(?=\s+(?:this|next|in|on|for|around|departing|returning|one[- ]way|round[- ]trip|"
        r"with|under|by|during|between|"
        r"(?:(?:near|at)\s+(?:the\s+)?)?(?:beginning|mid(?:dle)?|end|early|late)\b|"
        r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|"
        r"jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b|[?!.,]|$)"
    )

    patterns = [
        rf"\bfrom\s+([A-Za-z][A-Za-z\s.\-]{{1,35}}?)\s+(?:to|->|→)\s+([A-Za-z][A-Za-z\s.\-]{{1,35}}?){stop_tail}",
        rf"^([A-Za-z][A-Za-z\s.\-]{{1,30}}?)\s*(?:->|→|\bto\b)\s*([A-Za-z][A-Za-z\s.\-]{{1,30}}?){stop_tail}",
    ]
    for pat in patterns:
        m = re.search(pat, cleaned, re.I)
        if m:
            orig = re.sub(
                r"^(?:(?:find|search|book|show|get|check|track|monitor|watch)\s+)*(?:(?:the|me|for|a)\s+)*(?:cheapest\s+)?(?:(?:flights?|trips?|tickets?|fly(?:ing)?)\s+)*",
                "",
                m.group(1),
                flags=re.I,
            ).strip(" ,.-")
            dest = m.group(2).strip(" ,.-")
            if orig and dest:
                if (
                    orig.lower() == dest.lower()
                    or _normalize_location(orig)[0].upper() == _normalize_location(dest)[0].upper()
                ):
                    return None, None
                return orig, dest
    return None, None


def _parse_travel_window_text(text: str, today: datetime | None = None) -> dict[str, Any]:
    """Parses relative or explicit date/month expressions into flight_finder slot fields."""
    now = (today or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    raw = (text or "").strip()
    lower = _canonicalize_typo_months(raw.lower())
    slots: dict[str, Any] = {}

    if not raw:
        return slots

    pref_win = _extract_preferred_window_from_text(lower)

    def _with_pref(res: dict[str, Any]) -> dict[str, Any]:
        if pref_win:
            res["preferred_window"] = pref_win
        return res

    # Explicit two ISO or month-day dates: "2026-12-10 to 2026-12-24"
    iso_dates = re.findall(r"\b(20\d{2}-\d{2}-\d{2})\b", raw)
    if len(iso_dates) >= 2:
        slots["date"] = iso_dates[0]
        slots["return_date"] = iso_dates[1]
        slots["trip_type"] = "round_trip"
        slots["mode"] = "exact"
        return _with_pref(slots)
    if len(iso_dates) == 1:
        slots["date"] = iso_dates[0]
        slots["mode"] = "exact"
        return _with_pref(slots)

    # Relative month phrases
    if re.search(r"\bthis\s+month\b", lower):
        slots["search_month"] = now.strftime("%B %Y")
        slots["mode"] = "range"
        return _with_pref(slots)
    if re.search(r"\bnext\s+month\b", lower):
        nxt = _add_months(now.replace(day=1), 1)
        slots["search_month"] = nxt.strftime("%B %Y")
        slots["mode"] = "range"
        return _with_pref(slots)
    m_in_months = re.search(r"\bin\s+(\d+)\s+months?\b|\b(\d+)\s+months?\s+from\s+now\b", lower)
    if m_in_months:
        n_m = int(m_in_months.group(1) or m_in_months.group(2))
        tgt = _add_months(now.replace(day=1), max(1, min(n_m, 11)))
        slots["search_month"] = tgt.strftime("%B %Y")
        slots["mode"] = "range"
        return _with_pref(slots)
    if re.search(r"\bnext\s+week\b", lower):
        nxt_w = now + timedelta(days=7)
        slots["date"] = nxt_w.strftime("%Y-%m-%d")
        slots["date_end"] = (nxt_w + timedelta(days=7)).strftime("%Y-%m-%d")
        slots["mode"] = "range"
        return _with_pref(slots)

    # Check exact date with day number e.g. "Dec 19 to Jan 3" or "December 19"
    month_names_alt = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
    day_matches = list(re.finditer(rf"\b({month_names_alt})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*(20\d{{2}}))?\b", lower))
    if len(day_matches) >= 2:
        d1 = _parse_date(day_matches[0].group(0), today=now)
        d2 = _parse_date(day_matches[1].group(0), today=now)
        slots["date"] = d1
        slots["return_date"] = d2
        slots["trip_type"] = "round_trip"
        slots["mode"] = "exact"
        return _with_pref(slots)
    if len(day_matches) == 1:
        slots["date"] = _parse_date(day_matches[0].group(0), today=now)
        slots["mode"] = "exact"
        return _with_pref(slots)

    # Month names without day numbers e.g. "May", "May 2027", "May to July", "mid Septemeber"
    month_only = list(re.finditer(rf"\b({month_names_alt})(?:\s+(20\d{{2}}))?\b", lower))
    if len(month_only) >= 2:
        slots["search_month"] = month_only[0].group(0).strip().title()
        slots["end_month"] = month_only[1].group(0).strip().title()
        slots["mode"] = "range"
        return _with_pref(slots)
    if len(month_only) == 1:
        slots["search_month"] = month_only[0].group(0).strip().title()
        slots["mode"] = "range"
        return _with_pref(slots)

    # Implicit current month with explicit sub-month bucket ("beginning of the month", "near end of month")
    if pref_win and re.search(r"\bmonth\b", lower):
        slots["search_month"] = now.strftime("%B %Y")
        slots["mode"] = "range"
        slots["preferred_window"] = pref_win
        return slots

    return slots


def _parse_trip_duration_text(text: str) -> dict[str, Any]:
    """Parses one-way or round-trip stay length from natural text."""
    lower = (text or "").lower()
    slots: dict[str, Any] = {}
    if re.search(r"\bone[- ]?way\b", lower):
        slots["trip_type"] = "one_way"
        slots.pop("trip_days", None)
        return slots

    days = _parse_trip_days(text)
    if days:
        slots["trip_type"] = "round_trip"
        slots["trip_days"] = days[0]
    elif re.search(r"\bround[- ]?trip\b", lower):
        slots["trip_type"] = "round_trip"
    return slots


def _parse_baggage_text(text: str) -> dict[str, Any]:
    """Parses carry-on / checked bag intentions from natural text."""
    lower = (text or "").lower()
    slots: dict[str, Any] = {}
    if re.search(r"\bboth\b|\bcarry[- ]?on\s+and\s+checked\b", lower):
        slots["carry_on"] = 1
        slots["checked_bags"] = 1
    elif re.search(r"\bcarry[- ]?on\b", lower):
        m = re.search(r"(\d+)\s+carry[- ]?on", lower)
        slots["carry_on"] = int(m.group(1)) if m else 1
    elif re.search(r"\bchecked\b", lower):
        m = re.search(r"(\d+)\s+checked", lower)
        slots["checked_bags"] = int(m.group(1)) if m else 1
    elif re.search(r"\b(no bags|base fare|0 bags|zero bags)\b", lower):
        slots["carry_on"] = 0
        slots["checked_bags"] = 0
    return slots


def _regex_extract_intent(message: str, today: datetime | None = None) -> dict[str, Any]:
    """Deterministic fallback intent & slot extraction when Groq is unavailable."""
    now = today or datetime.now()
    lower = (message or "").lower().strip()

    if re.search(r"\b(stop|cancel|remove|delete)\b.*\b(track|tracker|tracking|alert)\b", lower):
        orig, dest = _parse_route_text(message)
        return {"intent": "flight_track_cancel", "slots": {"origin": orig, "destination": dest}}

    if re.search(r"\b(list|show|view|check)\b.*\b(trackers|tracking|tracked flights)\b", lower):
        return {"intent": "flight_track_list", "slots": {}}

    if re.search(r"\b(poll|refresh|update)\b.*\b(trackers|tracked flights|prices)\b", lower):
        return {"intent": "flight_track_poll", "slots": {}}

    is_track = bool(re.search(r"\b(track|monitor|watch|alert)\b", lower) and re.search(r"\b(flight|flights|trip|fare|price|route|to)\b", lower))
    orig, dest = _parse_route_text(message)
    win_slots = _parse_travel_window_text(message, today=now)
    dur_slots = _parse_trip_duration_text(message)
    bag_slots = _parse_baggage_text(message)

    is_flight = is_track or bool(
        re.search(r"\b(flight|flights|fly|flying|cheapest\s+trip|round[- ]?trip|one[- ]?way|airfare|ticket|student\s+(?:discount|fare|flight)s?)\b", lower)
        or (orig and dest and (win_slots or dur_slots))
    )

    if is_flight:
        slots: dict[str, Any] = {}
        if orig:
            slots["origin"] = orig
        if dest:
            slots["destination"] = dest
        slots.update(win_slots)
        slots.update(dur_slots)
        slots.update(bag_slots)
        if re.search(r"\bstudent\b", lower):
            slots["student"] = True
        return {
            "intent": "flight_track_add" if is_track else "flight_search",
            "slots": slots,
        }

    return {"intent": "web_search", "slots": {"query": message}}


def _llm_extract_intent(
    message: str,
    session: dict[str, Any],
    today: datetime,
) -> dict[str, Any]:
    """Uses Groq structured JSON extraction with automatic fallback to deterministic regex."""
    next_month = _add_months(today.replace(day=1), 1)
    pending = session.get("pending_flow")
    last_ctx = session.get("last_flight_context")

    system_prompt = (
        "You are Orion's dashboard intent router. Return ONLY valid JSON.\n"
        f"Today is {today.strftime('%Y-%m-%d')} ({today.strftime('%B %Y')}). Next month is {next_month.strftime('%B %Y')}.\n"
        "Allowed intents:\n"
        "- flight_search: user wants to find/compare flights or cheapest trip\n"
        "- flight_track_add: user wants to track/watch/monitor flight prices\n"
        "- flight_track_list: list active flight trackers\n"
        "- flight_track_poll: poll/check tracked flight prices now\n"
        "- flight_track_cancel: stop/cancel a flight tracker\n"
        "- last_flight: show previous/last flight search\n"
        "- weather: weather for a city\n"
        "- help: asking what the bot can do\n"
        "- web_search: anything else requiring general web search\n\n"
        "JSON schema:\n"
        '{"intent": "...", "slots": {"origin": null, "destination": null, '
        '"date": null, "return_date": null, "search_month": null, "end_month": null, '
        '"preferred_window": null, '
        '"trip_type": null, "trip_days": null, "carry_on": null, "checked_bags": null, '
        '"airline": null, "cabin": null, "passengers": null, "student": null, "end_date": null, "city": null, "query": null}}\n'
        "Rules:\n"
        "- Convert 'this month' to current Month Year; 'next month' to next Month Year.\n"
        "- If user mentions part of a month ('beginning of the month', 'early May', 'mid September', 'near end of month'), set preferred_window to 'beginning', 'mid', or 'end'.\n"
        "- Convert durations like '2 weeks' to trip_days: 14 and trip_type: 'round_trip'.\n"
        "- If user says 'one way', set trip_type: 'one_way' and trip_days: null.\n"
        "- If user mentions student, student discount, student fare, or student flights, set student: true.\n"
        "- If user references 'this route' or 'track it', inherit slots from last_flight_context if provided.\n"
        "- Only include non-null fields when known; use null otherwise."
    )
    user_prompt = (
        f"Pending flow: {pending}\n"
        f"Last flight context: {last_ctx}\n"
        f"User message: {message}"
    )

    for model_name in (None, FALLBACK_MODEL):
        try:
            raw = client.chat_json(user_prompt, system=system_prompt, model=model_name, max_tokens=600)
            if isinstance(raw, dict) and raw.get("intent"):
                slots = raw.get("slots") if isinstance(raw.get("slots"), dict) else {}
                clean_slots = {k: v for k, v in slots.items() if v is not None and v != ""}
                return {"intent": str(raw["intent"]), "slots": clean_slots}
        except Exception:
            continue

    return _regex_extract_intent(message, today=today)


def _normalize_relative_slots(slots: dict[str, Any], today: datetime) -> dict[str, Any]:
    """Normalizes LLM or deterministic slot fields into flight_finder-compatible keys."""
    out = {k: v for k, v in (slots or {}).items() if v is not None and v != ""}

    # Normalize trip_type
    tt = str(out.get("trip_type") or "").strip().lower().replace("-", "_").replace(" ", "_")
    if tt in ("oneway", "one_way"):
        out["trip_type"] = "one_way"
        out.pop("trip_days", None)
    elif tt in ("roundtrip", "round_trip"):
        out["trip_type"] = "round_trip"

    # Normalize trip_days
    if out.get("trip_days") is not None and out.get("trip_type") != "one_way":
        parsed_days = _parse_trip_days(out["trip_days"])
        if parsed_days:
            out["trip_days"] = parsed_days[0]
            out.setdefault("trip_type", "round_trip")
        else:
            out.pop("trip_days", None)

    # Normalize preferred_window
    if "preferred_window" in out:
        norm_pw = _normalize_preferred_window(out.get("preferred_window"))
        if norm_pw:
            out["preferred_window"] = norm_pw
        else:
            out.pop("preferred_window", None)

    # Normalize relative search_month phrases (and extract embedded preferred_window / typo months)
    sm = str(out.get("search_month") or "").strip()
    if sm:
        low_sm = _canonicalize_typo_months(sm.lower())
        embedded_pw = _extract_preferred_window_from_text(low_sm)
        if embedded_pw and not out.get("preferred_window"):
            out["preferred_window"] = embedded_pw
        if "this month" in low_sm or (embedded_pw and re.search(r"\bof\s+(?:the\s+)?month\b", low_sm)):
            out["search_month"] = today.strftime("%B %Y")
        elif "next month" in low_sm:
            out["search_month"] = _add_months(today.replace(day=1), 1).strftime("%B %Y")
        else:
            month_names_alt = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
            m_clean = re.search(rf"\b({month_names_alt})(?:\s+(20\d{{2}}))?\b", low_sm)
            if m_clean:
                out["search_month"] = m_clean.group(0).strip().title()

    em = str(out.get("end_month") or "").strip()
    if em:
        low_em = _canonicalize_typo_months(em.lower())
        month_names_alt = "|".join(sorted(_MONTH_MAP.keys(), key=len, reverse=True))
        m_end = re.search(rf"\b({month_names_alt})(?:\s+(20\d{{2}}))?\b", low_em)
        if m_end:
            out["end_month"] = m_end.group(0).strip().title()

    # Normalize student flag to bool when present
    if "student" in out:
        val = out["student"]
        if isinstance(val, bool):
            out["student"] = val
        elif isinstance(val, str):
            out["student"] = val.strip().lower() in ("1", "true", "yes", "on")
        else:
            out["student"] = bool(val)

    return out


def _shift_slots_month(slots: dict[str, Any], delta_months: int, today: datetime) -> dict[str, Any]:
    """Shifts a search window or exact dates forward by delta_months."""
    out = dict(slots)
    if out.get("search_month"):
        bounds = _parse_month_bounds(str(out["search_month"]), today=today)
        if bounds:
            nxt = _add_months(bounds[0].replace(day=1), delta_months)
            out["search_month"] = nxt.strftime("%B %Y")
            if out.get("end_month"):
                end_bounds = _parse_month_bounds(str(out["end_month"]), today=today, min_dt=bounds[0])
                if end_bounds:
                    out["end_month"] = _add_months(end_bounds[0].replace(day=1), delta_months).strftime("%B %Y")
            out.pop("window_start", None)
            out.pop("window_end", None)
            out.pop("date", None)
            out.pop("date_end", None)
            return out
    if out.get("window_start"):
        try:
            ws = datetime.strptime(str(out["window_start"]), "%Y-%m-%d")
            nxt = _add_months(ws.replace(day=1), delta_months)
            out["search_month"] = nxt.strftime("%B %Y")
            out.pop("window_start", None)
            out.pop("window_end", None)
            out.pop("date", None)
            out.pop("date_end", None)
            return out
        except Exception:
            pass
    if out.get("date"):
        try:
            d0 = datetime.strptime(_parse_date(str(out["date"]), today=today), "%Y-%m-%d")
            d0_new = _add_months(d0, delta_months)
            out["date"] = d0_new.strftime("%Y-%m-%d")
            if out.get("return_date"):
                d1 = datetime.strptime(_parse_date(str(out["return_date"]), today=today), "%Y-%m-%d")
                diff = max(1, (d1 - d0).days)
                out["return_date"] = (d0_new + timedelta(days=diff)).strftime("%Y-%m-%d")
            return out
        except Exception:
            pass
    out["search_month"] = _add_months(today.replace(day=1), delta_months).strftime("%B %Y")
    out["mode"] = "range"
    return out


def _extract_result_airlines(result: dict[str, Any] | None) -> list[str]:
    """Extracts deduplicated carrier names from a structured flight search result."""
    if not isinstance(result, dict):
        return []
    airlines: list[str] = []
    seen: set[str] = set()

    def _add(name: Any) -> None:
        if isinstance(name, str):
            cleaned = name.strip()
            key = cleaned.lower()
            if cleaned and key not in seen:
                seen.add(key)
                airlines.append(cleaned)

    best_opt = result.get("best_option")
    if isinstance(best_opt, dict):
        _add(best_opt.get("airline"))

    top_opts = result.get("top_options")
    if isinstance(top_opts, list):
        for opt in top_opts:
            if isinstance(opt, dict):
                _add(opt.get("airline"))

    return airlines


def _build_flight_followups(
    search_params: dict[str, Any],
    result: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Builds contextual one-tap follow-up chips for a completed flight search."""
    if not search_params or not search_params.get("origin") or not search_params.get("destination"):
        return _starter_chips()

    carry_on = int(search_params.get("carry_on") or 0)
    trip_type = search_params.get("trip_type", "round_trip")
    trip_days = search_params.get("trip_days")

    chips: list[dict[str, Any]] = [
        {
            "label": "Track this route",
            "action": {"type": "track_from_context", "payload": search_params},
        },
        {
            "label": "+1 Carry-on" if carry_on == 0 else "0 Bags (base)",
            "action": {
                "type": "refine_flight",
                "payload": {**search_params, "carry_on": 0 if carry_on > 0 else 1},
            },
        },
        {
            "label": "Try next month",
            "action": {
                "type": "refine_flight",
                "payload": {**search_params, "shift_month": 1},
            },
        },
    ]

    is_range = bool(
        search_params.get("mode") == "range"
        or (isinstance(result, dict) and result.get("mode") == "range")
    )
    if is_range:
        price_ranges = result.get("price_ranges") if isinstance(result, dict) else None
        current_pref = _normalize_preferred_window(search_params.get("preferred_window"))
        if isinstance(price_ranges, list) and price_ranges:
            if current_pref is None:
                sel = next((b for b in price_ranges if isinstance(b, dict) and b.get("selected")), None)
                if sel:
                    current_pref = _normalize_preferred_window(sel.get("bucket"))
            priced_buckets = [
                b for b in price_ranges
                if isinstance(b, dict) and b.get("min_price") is not None
            ]
            candidate_buckets = priced_buckets if priced_buckets else [b for b in price_ranges if isinstance(b, dict)]
            added_buckets = 0
            for b in candidate_buckets:
                b_key = _normalize_preferred_window(b.get("bucket"))
                if not b_key or b_key == current_pref:
                    continue
                b_label = str(b.get("label") or b_key.capitalize()).strip()
                chips.append({
                    "label": b_label,
                    "action": {
                        "type": "refine_flight",
                        "payload": {**search_params, "preferred_window": b_key},
                    },
                })
                added_buckets += 1
                if added_buckets >= 2:
                    break
        elif current_pref:
            for b_key, b_label in (("beginning", "Beginning"), ("mid", "Mid"), ("end", "End")):
                if b_key == current_pref:
                    continue
                chips.append({
                    "label": b_label,
                    "action": {
                        "type": "refine_flight",
                        "payload": {**search_params, "preferred_window": b_key},
                    },
                })

    if isinstance(result, dict):
        airlines_found = [
            a for a in _extract_result_airlines(result)
            if a.strip().lower() not in ("available airline", "unknown", "google flights")
        ]
        raw_discounts = result.get("discounts")
        discount_list = raw_discounts if isinstance(raw_discounts, list) else []
        student_offers = [
            d for d in discount_list
            if isinstance(d, dict) and d.get("category") == "student"
        ]
        if not student_offers and airlines_found:
            student_offers = [
                d for d in match_flight_discounts(airlines_found, profile={"student": True})
                if d.get("category") == "student"
            ]
        matched_airlines = airlines_found or list(
            dict.fromkeys(
                str(d.get("carrier")).strip()
                for d in discount_list
                if isinstance(d, dict) and d.get("carrier")
            )
        )
        if not search_params.get("student") and student_offers:
            chips.append({
                "label": "Check student discounts",
                "action": {
                    "type": "check_student_discounts",
                    "payload": {
                        "airlines": matched_airlines,
                        "search_params": search_params,
                    },
                },
            })
        if matched_airlines or discount_list:
            chips.append({
                "label": "Get Coupon",
                "action": {
                    "type": "get_coupon",
                    "payload": {
                        "airlines": matched_airlines,
                        "search_params": search_params,
                    },
                },
            })

    if trip_type == "one_way":
        chips.append({
            "label": "Try 2-week round-trip",
            "action": {
                "type": "refine_flight",
                "payload": {**search_params, "trip_type": "round_trip", "trip_days": 14},
            },
        })
    else:
        alt_days = 7 if trip_days != 7 else 21
        alt_label = "Try 1 week" if alt_days == 7 else "Try 3 weeks"
        chips.append({
            "label": alt_label,
            "action": {
                "type": "refine_flight",
                "payload": {**search_params, "trip_type": "round_trip", "trip_days": alt_days},
            },
        })
        chips.append({
            "label": "Switch to one-way",
            "action": {
                "type": "refine_flight",
                "payload": {**search_params, "trip_type": "one_way", "trip_days": None},
            },
        })

    return chips


def _build_tracker_followups(trackers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    chips: list[dict[str, Any]] = []
    if trackers:
        chips.append({"label": "Poll all now", "action": {"type": "poll_trackers", "payload": {}}})
    chips.append({"label": "Track a new route", "action": {"type": "start_flow", "payload": {"intent": "flight_track_add"}}})
    chips.append({"label": "Guided flight search", "action": {"type": "start_flow", "payload": {"intent": "flight_search"}}})
    return chips


def _ask_missing_slot(
    session_id: str,
    intent: str,
    slots: dict[str, Any],
    today: datetime,
) -> dict[str, Any] | None:
    """Checks required slots for flight search/track and returns a follow-up prompt if incomplete."""
    orig = slots.get("origin")
    dest = slots.get("destination")
    same_route = bool(
        orig
        and dest
        and _normalize_location(str(orig))[0].upper() == _normalize_location(str(dest))[0].upper()
    )
    if same_route:
        slots.pop("origin", None)
        slots.pop("destination", None)
        orig = None
        dest = None
    if not orig or not dest:
        _SESSIONS.set_pending_flow(
            session_id,
            {"intent": intent, "slots": slots, "awaiting_field": "route", "created_at": time.time()},
        )
        verb = "track" if intent == "flight_track_add" else "search"
        msg = (
            "Your origin and destination are the same. Which city are you flying from, and where to?"
            if same_route
            else f"Which route would you like to {verb}? Type a city pair (for example, Ottawa to Dubai) or pick an example:"
        )
        return {
            "status": "completed",
            "assistant_state": "awaiting_followup",
            "message": msg,
            "followups": [
                {"label": "Ottawa → Dubai", "action": {"type": "fill_slot", "payload": {"origin": "Ottawa", "destination": "Dubai"}}},
                {"label": "Ottawa → London", "action": {"type": "fill_slot", "payload": {"origin": "Ottawa", "destination": "London"}}},
                {"label": "Ottawa → Tokyo", "action": {"type": "fill_slot", "payload": {"origin": "Ottawa", "destination": "Tokyo"}}},
                {"label": "Cancel", "action": {"type": "cancel_flow", "payload": {}}},
            ],
        }

    has_window = bool(slots.get("search_month") or slots.get("date") or slots.get("date_end") or slots.get("window_start"))
    if not has_window:
        _SESSIONS.set_pending_flow(
            session_id,
            {"intent": intent, "slots": slots, "awaiting_field": "travel_window", "created_at": time.time()},
        )
        m0 = today.strftime("%B %Y")
        m1 = _add_months(today.replace(day=1), 1).strftime("%B %Y")
        m2 = _add_months(today.replace(day=1), 2).strftime("%B %Y")
        return {
            "status": "completed",
            "assistant_state": "awaiting_followup",
            "message": f"When are you looking to travel from {orig} to {dest}? Pick a month or type exact dates:",
            "followups": [
                {"label": f"This month ({today.strftime('%b')})", "action": {"type": "fill_slot", "payload": {"search_month": m0, "mode": "range"}}},
                {"label": f"Next month ({_add_months(today.replace(day=1), 1).strftime('%b')})", "action": {"type": "fill_slot", "payload": {"search_month": m1, "mode": "range"}}},
                {"label": _add_months(today.replace(day=1), 2).strftime("%B %Y"), "action": {"type": "fill_slot", "payload": {"search_month": m2, "mode": "range"}}},
                {"label": "Cancel", "action": {"type": "cancel_flow", "payload": {}}},
            ],
        }

    is_range = bool(
        slots.get("mode") == "range"
        or slots.get("search_month")
        or slots.get("end_month")
        or slots.get("date_end")
        or (slots.get("date") and not slots.get("return_date") and slots.get("trip_type") != "one_way")
    )
    if is_range and slots.get("trip_type") != "one_way" and not slots.get("trip_days"):
        _SESSIONS.set_pending_flow(
            session_id,
            {"intent": intent, "slots": slots, "awaiting_field": "trip_duration", "created_at": time.time()},
        )
        return {
            "status": "completed",
            "assistant_state": "awaiting_followup",
            "message": f"Got it — {orig} to {dest}. Is this a one-way flight or a round trip, and for how long?",
            "followups": [
                {"label": "One-way", "action": {"type": "fill_slot", "payload": {"trip_type": "one_way", "trip_days": None}}},
                {"label": "1 week RT", "action": {"type": "fill_slot", "payload": {"trip_type": "round_trip", "trip_days": 7}}},
                {"label": "2 weeks RT", "action": {"type": "fill_slot", "payload": {"trip_type": "round_trip", "trip_days": 14}}},
                {"label": "3 weeks RT", "action": {"type": "fill_slot", "payload": {"trip_type": "round_trip", "trip_days": 21}}},
                {"label": "1 month RT", "action": {"type": "fill_slot", "payload": {"trip_type": "round_trip", "trip_days": 30}}},
            ],
        }

    if intent == "flight_track_add" and slots.get("needs_tracker_options"):
        _SESSIONS.set_pending_flow(
            session_id,
            {"intent": intent, "slots": slots, "awaiting_field": "tracker_options", "created_at": time.time()},
        )
        end_14 = (today + timedelta(days=14)).strftime("%Y-%m-%d")
        end_30 = (today + timedelta(days=30)).strftime("%Y-%m-%d")
        return {
            "status": "completed",
            "assistant_state": "awaiting_followup",
            "message": f"How would you like to monitor {orig} → {dest}? Choose baggage & monitoring horizon:",
            "followups": [
                {"label": "14 days · Base fare", "action": {"type": "fill_slot", "payload": {"end_date": end_14, "carry_on": 0, "needs_tracker_options": False}}},
                {"label": "14 days · +1 Carry-on", "action": {"type": "fill_slot", "payload": {"end_date": end_14, "carry_on": 1, "needs_tracker_options": False}}},
                {"label": "30 days · Base fare", "action": {"type": "fill_slot", "payload": {"end_date": end_30, "carry_on": 0, "needs_tracker_options": False}}},
                {"label": "Cancel", "action": {"type": "cancel_flow", "payload": {}}},
            ],
        }

    return None


def _execute_flight_search_async(session_id: str, slots: dict[str, Any], today: datetime) -> dict[str, Any]:
    """Validates search window upfront and dispatches headless search in background task."""
    params = dict(slots)
    if params.get("window_start") and params.get("window_end") and not params.get("search_month"):
        params.setdefault("date", params["window_start"])
        params.setdefault("date_end", params["window_end"])
        params["mode"] = "range"

    check = _resolve_search_window(params, today=today)
    if check["kind"] == "clarification_needed":
        return _ask_missing_slot(session_id, "flight_search", params, today) or {
            "status": "completed",
            "assistant_state": "awaiting_followup",
            "message": check["message"],
            "followups": _starter_chips(),
        }
    if check["kind"] == "error":
        _SESSIONS.set_pending_flow(session_id, None)
        return {
            "status": "completed",
            "assistant_state": "error",
            "message": check["message"],
            "followups": [
                {"label": "Try next month", "action": {"type": "refine_flight", "payload": {**params, "shift_month": 1}}},
                {"label": "Guided flight search", "action": {"type": "start_flow", "payload": {"intent": "flight_search"}}},
            ],
        }

    _SESSIONS.set_pending_flow(session_id, None)
    orig = params.get("origin", "")
    dest = params.get("destination", "")
    initial_msg = f"Scanning Google Flights for {orig} → {dest}..."

    def _run(emit_progress: Callable[[str], None]) -> dict[str, Any]:
        res = flight_finder_structured(params, on_progress=emit_progress, allow_open_browser=False)
        if res.get("status") in ("ok", "cached"):
            _SESSIONS.set_last_flight_context(session_id, res.get("search_params"))
            return {
                "status": "completed",
                "assistant_state": "success",
                "message": res["summary"],
                "card": {"type": "flight_search", "data": res},
                "followups": _build_flight_followups(res.get("search_params", {}), result=res),
            }
        return {
            "status": "completed",
            "assistant_state": "error",
            "message": res.get("summary") or "No matching flights found.",
            "followups": [
                {"label": "Try next month", "action": {"type": "refine_flight", "payload": {**params, "shift_month": 1}}},
                {"label": "Guided flight search", "action": {"type": "start_flow", "payload": {"intent": "flight_search"}}},
            ],
        }

    task_id = _TASKS.start_task(session_id, initial_msg, _run)
    return {
        "status": "running",
        "task_id": task_id,
        "assistant_state": "searching",
        "latest_progress": initial_msg,
    }


def _execute_flight_track_async(session_id: str, slots: dict[str, Any]) -> dict[str, Any]:
    """Dispatches add_flight_tracker in background task and returns task handle."""
    _SESSIONS.set_pending_flow(session_id, None)
    orig = str(slots.get("origin") or "")
    dest = str(slots.get("destination") or "")
    initial_msg = f"Setting up flight price tracker for {orig} → {dest}..."

    def _run(emit_progress: Callable[[str], None]) -> dict[str, Any]:
        is_flex = bool(
            slots.get("mode") == "range"
            or slots.get("mode") == "flexible"
            or slots.get("search_month")
            or slots.get("end_month")
            or slots.get("date_end")
            or slots.get("window_start")
        )
        res = add_flight_tracker(
            origin=orig,
            destination=dest,
            date=str(slots.get("date") or slots.get("window_start") or ""),
            return_date=slots.get("return_date"),
            end_date=slots.get("end_date"),
            carry_on=int(slots.get("carry_on") or 0),
            checked_bags=int(slots.get("checked_bags") or 0),
            airline=slots.get("airline"),
            cabin=str(slots.get("cabin") or "economy"),
            passengers=int(slots.get("passengers") or 1),
            mode="flexible" if is_flex else "exact",
            trip_type=slots.get("trip_type"),
            date_end=slots.get("date_end") or slots.get("window_end"),
            search_month=slots.get("search_month"),
            end_month=slots.get("end_month"),
            trip_days=slots.get("trip_days"),
            currency=str(slots.get("currency") or "CAD"),
            on_progress=emit_progress,
            preferred_window=slots.get("preferred_window"),
        )
        if res.get("status") == "success":
            trackers = list_flight_trackers_structured(include_expired=False)
            return {
                "status": "completed",
                "assistant_state": "success",
                "message": res.get("message", "Flight tracker added."),
                "card": {
                    "type": "flight_trackers",
                    "trackers": trackers,
                    "poll_status": get_poll_status(),
                },
                "followups": _build_tracker_followups(trackers),
            }
        return {
            "status": "completed",
            "assistant_state": "error",
            "message": res.get("message", "Could not create flight tracker."),
            "followups": [
                {"label": "Try again", "action": {"type": "start_flow", "payload": {"intent": "flight_track_add"}}},
                {"label": "List active trackers", "action": {"type": "list_trackers", "payload": {}}},
            ],
        }

    task_id = _TASKS.start_task(session_id, initial_msg, _run)
    return {
        "status": "running",
        "task_id": task_id,
        "assistant_state": "searching",
        "latest_progress": initial_msg,
    }


def start_poll_trackers_task(session_id: str = "default", tracker_id: str | None = None) -> dict[str, Any]:
    """Starts an async background poll of active flight trackers."""
    active = get_active_trackers()
    if not active:
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": "You have no active flight trackers to poll right now.",
            "card": {"type": "flight_trackers", "trackers": [], "poll_status": get_poll_status()},
            "followups": _build_tracker_followups([]),
        }

    if tracker_id:
        target = next((t for t in active if t.get("id") == tracker_id), None)
        if not target:
            return {
                "status": "completed",
                "assistant_state": "error",
                "message": f"No active tracker found with id '{tracker_id}'.",
                "followups": _build_tracker_followups(list_flight_trackers_structured()),
            }
        initial_msg = f"Polling current fares for {target.get('origin')} → {target.get('destination')}..."
    else:
        initial_msg = f"Polling {len(active)} active flight tracker(s)..."

    def _run(emit_progress: Callable[[str], None]) -> dict[str, Any]:
        alerts: list[dict[str, Any]] = []
        try:
            if tracker_id:
                target = next((t for t in get_active_trackers() if t.get("id") == tracker_id), None)
                if target:
                    emit_progress(f"Checking {target.get('origin')} → {target.get('destination')}...")
                    alert = poll_tracker(target)
                    if alert:
                        alerts.append(alert)
            else:
                emit_progress(f"Checking {len(active)} active flight tracker(s)...")
                alerts = poll_all_active_trackers()
        except FlightQuotaExceededError as exc:
            trackers = list_flight_trackers_structured(include_expired=False)
            return {
                "status": "completed",
                "assistant_state": "error",
                "message": f"Flight polling paused due to SerpApi quota limit: {exc}",
                "card": {
                    "type": "flight_trackers",
                    "trackers": trackers,
                    "poll_status": get_poll_status(),
                },
                "followups": _build_tracker_followups(trackers),
            }

        trackers = list_flight_trackers_structured(include_expired=False)
        if alerts:
            drop_notes = "; ".join(
                f"{a['origin']} → {a['destination']} dropped ${a['drop_amount']} to ${a['new_price']}"
                for a in alerts
            )
            msg = f"Price drop detected: {drop_notes}."
        else:
            msg = f"Polled {1 if tracker_id else len(active)} active tracker(s). Current lowest fares updated."

        return {
            "status": "completed",
            "assistant_state": "success",
            "message": msg,
            "card": {
                "type": "flight_trackers",
                "trackers": trackers,
                "poll_status": get_poll_status(),
            },
            "followups": _build_tracker_followups(trackers),
        }

    task_id = _TASKS.start_task(session_id, initial_msg, _run)
    return {
        "status": "running",
        "task_id": task_id,
        "assistant_state": "searching",
        "latest_progress": initial_msg,
    }


def _handle_action(
    session: dict[str, Any],
    action: dict[str, Any],
    today: datetime,
) -> dict[str, Any]:
    session_id = session["session_id"]
    a_type = str(action.get("type") or "").strip()
    payload = action.get("payload") if isinstance(action.get("payload"), dict) else {}

    if a_type == "set_persona":
        target = "noiro" if str(payload.get("persona") or "").strip().lower() == "noiro" else "orion"
        _SESSIONS.set_persona(session_id, target)
        if target == "noiro":
            health = noiro_client.check_health(timeout=1.5)
            if not health.get("online"):
                return {
                    "status": "completed",
                    "assistant_state": "error",
                    "persona": "noiro",
                    "mood": "irritated_sharp",
                    "message": (
                        f"Noiro is offline — local server ({health.get('url')}) is unreachable. "
                        "No silent cloud fallback was used."
                    ),
                    "followups": _noiro_followups(offline=True),
                }
            return {
                "status": "completed",
                "assistant_state": "idle",
                "persona": "noiro",
                "mood": "polite_cold",
                "message": (
                    "Noiro online. Speak plainly — I have no patience for polite fiction, "
                    "and read-only `/search`, `/scrape`, `/stock`, and verified links are wired here."
                ),
                "followups": _noiro_followups(offline=False),
            }
        return {
            "status": "completed",
            "assistant_state": "idle",
            "persona": "orion",
            "message": "Orion restored. All flight, tracker, and assistant systems are back online.",
            "followups": _starter_chips(),
        }

    if a_type == "cancel_flow":
        _SESSIONS.set_pending_flow(session_id, None)
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": "Cancelled that flow. What would you like to do next?",
            "followups": _starter_chips(),
        }

    if a_type == "show_help":
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": (
                "I can search live Google Flights (exact dates or flexible month/duration windows), "
                "track routes for price drops, check live weather, and search the web."
            ),
            "followups": _starter_chips(),
        }

    if a_type == "list_trackers":
        include_expired = bool(payload.get("include_expired", False))
        trackers = list_flight_trackers_structured(include_expired=include_expired)
        if not trackers:
            msg = "You have no active flight price trackers right now."
        else:
            msg = f"You have {sum(1 for t in trackers if t['status'] == 'ACTIVE')} active flight tracker(s)."
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": msg,
            "card": {
                "type": "flight_trackers",
                "trackers": trackers,
                "poll_status": get_poll_status(),
            },
            "followups": _build_tracker_followups(trackers),
        }

    if a_type == "cancel_tracker":
        tid = str(payload.get("tracker_id") or "").strip()
        if tid:
            res = cancel_flight_tracker_by_id(tid)
            msg = res.get("message", "Tracker updated.")
        else:
            msg = cancel_flight_tracker(
                origin=str(payload.get("origin") or ""),
                destination=str(payload.get("destination") or ""),
            )
        _SESSIONS.set_pending_flow(session_id, None)
        trackers = list_flight_trackers_structured(include_expired=False)
        return {
            "status": "completed",
            "assistant_state": "success" if "Stopped" in msg else "idle",
            "message": msg,
            "card": {
                "type": "flight_trackers",
                "trackers": trackers,
                "poll_status": get_poll_status(),
            },
            "followups": _build_tracker_followups(trackers),
        }

    if a_type == "poll_trackers":
        tid = payload.get("tracker_id")
        return start_poll_trackers_task(session_id=session_id, tracker_id=str(tid) if tid else None)

    if a_type == "show_last_search":
        res = flight_finder_structured({"mode": "open_browser"}, allow_open_browser=False)
        if res.get("status") == "cached":
            _SESSIONS.set_last_flight_context(session_id, res.get("search_params"))
            return {
                "status": "completed",
                "assistant_state": "success",
                "message": res["summary"],
                "card": {"type": "flight_search", "data": res},
                "followups": _build_flight_followups(res.get("search_params", {}), result=res),
            }
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": res.get("summary") or "No saved flight search yet.",
            "followups": _starter_chips(),
        }

    if a_type in ("check_student_discounts", "get_coupon"):
        is_student_action = a_type == "check_student_discounts"
        raw_airlines = payload.get("airlines")
        airlines: list[str] = []
        if isinstance(raw_airlines, list):
            airlines = [str(a).strip() for a in raw_airlines if isinstance(a, str) and a.strip()]
        elif isinstance(raw_airlines, str) and raw_airlines.strip():
            airlines = [raw_airlines.strip()]

        search_params = (
            dict(payload["search_params"])
            if isinstance(payload.get("search_params"), dict)
            else dict(session.get("last_flight_context") or {})
        )
        stored_discounts: list[dict[str, Any]] = []
        tracker_route = ""

        tracker_id = str(payload.get("tracker_id") or "").strip()
        if tracker_id:
            all_trackers = list_flight_trackers_structured(include_expired=True)
            matched_trk = next((t for t in all_trackers if t.get("id") == tracker_id), None)
            if matched_trk:
                if matched_trk.get("origin") and matched_trk.get("destination"):
                    tracker_route = f"{matched_trk['origin']} → {matched_trk['destination']}"
                if isinstance(matched_trk.get("discounts"), list):
                    stored_discounts = [d for d in matched_trk["discounts"] if isinstance(d, dict)]
                if not airlines:
                    for cand in (matched_trk.get("best_airline"), matched_trk.get("airline")):
                        if isinstance(cand, str) and cand.strip():
                            airlines.append(cand.strip())
                    if not airlines and stored_discounts:
                        airlines = [
                            str(d.get("carrier")).strip()
                            for d in stored_discounts
                            if isinstance(d.get("carrier"), str) and d.get("carrier").strip()
                        ]

        if not airlines and not tracker_id:
            cached = flight_finder_structured({"mode": "open_browser"}, allow_open_browser=False)
            if cached.get("status") == "cached":
                airlines = _extract_result_airlines(cached)
                if not search_params and isinstance(cached.get("search_params"), dict):
                    search_params = dict(cached["search_params"])

        clean_airlines = [
            a for a in airlines
            if a.strip().lower() not in ("available airline", "unknown", "google flights")
        ]

        base_prefs = dict(get_travel_prefs() or {})
        if is_student_action:
            profile = {**base_prefs, "student": True}
        else:
            profile = dict(base_prefs)
            if "student" in payload and payload.get("student") is not None:
                profile["student"] = bool(payload.get("student"))

        offers = match_flight_discounts(clean_airlines, profile=profile) if clean_airlines else []
        if not offers and stored_discounts:
            if is_student_action:
                offers = [
                    d for d in stored_discounts
                    if str(d.get("category") or "").lower() != "coupon_lookup"
                ]
            else:
                offers = list(stored_discounts)

        next_followups = (
            _build_flight_followups({**search_params, **({"student": True} if is_student_action else {})})
            if search_params
            else _starter_chips()
        )

        if not offers:
            carrier_note = f" for {', '.join(clean_airlines)}" if clean_airlines else (f" for {tracker_route}" if tracker_route else "")
            empty_msg = (
                f"No verified student discount programs matched{carrier_note}."
                if is_student_action
                else f"No airline discounts or coupon links matched{carrier_note}."
            )
            return {
                "status": "completed",
                "assistant_state": "idle",
                "message": empty_msg,
                "spoken": "",
                "discounts": [],
                "followups": next_followups,
            }

        verified_offers = [
            o for o in offers
            if str(o.get("category") or "").strip().lower() != "coupon_lookup"
        ]
        lookup_offers = [
            o for o in offers
            if str(o.get("category") or "").strip().lower() == "coupon_lookup"
        ]

        if is_student_action:
            if verified_offers:
                spoken = format_discounts_spoken(verified_offers)
                header = spoken or "Verified student & airline discounts:"
            else:
                carriers_txt = ", ".join(clean_airlines) or tracker_route or "these carriers"
                spoken = (
                    f"No verified student discount programs matched for {carriers_txt}, "
                    f"but coupon lookup links are available."
                )
                header = spoken
        else:
            spoken = format_discounts_spoken(offers)
            header = spoken or (
                f"Airline discounts & coupon links for {tracker_route}:"
                if tracker_route
                else "Airline discounts & coupon links:"
            )

        lines = [header]
        discount_links: list[dict[str, str]] = []
        seen_urls: set[str] = set()

        for offer in offers:
            carrier = str(offer.get("carrier") or "").strip()
            prog = str(offer.get("program_name") or carrier or "Airline Offer").strip()
            promo = offer.get("promo_code")
            summary = str(offer.get("summary") or "").strip()
            eligibility = str(offer.get("eligibility") or "").strip()
            promo_part = f" (Promo code: {promo})" if promo else ""
            elig_part = f" — Eligibility: {eligibility}" if eligibility else ""
            lines.append(f"- {prog}{promo_part}: {summary}{elig_part}")

            official_url = str(offer.get("official_url") or "").strip()
            if official_url and is_safe_discount_url(official_url) and official_url not in seen_urls:
                seen_urls.add(official_url)
                domain = urllib.parse.urlparse(official_url).netloc.replace("www.", "")
                snippet = f"Promo code: {promo} · {summary}" if promo else summary
                discount_links.append({
                    "title": f"{carrier} — {prog}" if carrier and carrier.lower() not in prog.lower() else prog,
                    "url": official_url,
                    "domain": domain,
                    "snippet": snippet,
                })

            lookup_url = str(offer.get("coupon_lookup_url") or offer.get("web_lookup_url") or "").strip()
            if lookup_url and is_safe_discount_url(lookup_url) and lookup_url not in seen_urls:
                seen_urls.add(lookup_url)
                domain = urllib.parse.urlparse(lookup_url).netloc.replace("www.", "")
                c_title = f"{carrier or prog} — Coupon Lookup"
                discount_links.append({
                    "title": c_title,
                    "url": lookup_url,
                    "domain": domain,
                    "snippet": summary or f"Community promo codes for {carrier or prog}",
                })

        card_title = (
            "Verified Student & Airline Discounts"
            if (is_student_action and verified_offers)
            else "Airline Coupon & Discount Links"
        )
        resp: dict[str, Any] = {
            "status": "completed",
            "assistant_state": "success",
            "message": "\n".join(lines),
            "spoken": spoken,
            "discounts": offers,
            "followups": next_followups,
        }
        if discount_links:
            resp["card"] = _build_web_links_card(discount_links, card_title, False)
        return resp

    if a_type == "start_flow":
        intent = str(payload.get("intent") or "flight_search")
        if intent == "flight_track_cancel":
            trackers = list_flight_trackers_structured(include_expired=False)
            if not trackers:
                return {
                    "status": "completed",
                    "assistant_state": "idle",
                    "message": "You don't have any active flight trackers to cancel.",
                    "followups": _starter_chips(),
                }
            chips = [
                {
                    "label": f"Stop {t['origin']} → {t['destination']} ({t['id']})",
                    "action": {"type": "cancel_tracker", "payload": {"tracker_id": t["id"]}},
                }
                for t in trackers[:4]
            ]
            chips.append({"label": "Cancel", "action": {"type": "cancel_flow", "payload": {}}})
            return {
                "status": "completed",
                "assistant_state": "awaiting_followup",
                "message": "Which flight tracker would you like to stop?",
                "followups": chips,
            }

        init_slots = dict(payload.get("slots") or {})
        if intent == "flight_track_add":
            init_slots.setdefault("needs_tracker_options", True)
        prompt = _ask_missing_slot(session_id, intent, init_slots, today)
        if prompt:
            return prompt
        return _execute_flight_track_async(session_id, init_slots) if intent == "flight_track_add" else _execute_flight_search_async(session_id, init_slots, today)

    if a_type == "fill_slot":
        pending = session.get("pending_flow") or {"intent": "flight_search", "slots": {}}
        intent = pending.get("intent", "flight_search")
        merged = dict(pending.get("slots") or {})
        for k, v in payload.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        merged = _normalize_relative_slots(merged, today)
        prompt = _ask_missing_slot(session_id, intent, merged, today)
        if prompt:
            return prompt
        if intent == "flight_track_add":
            return _execute_flight_track_async(session_id, merged)
        return _execute_flight_search_async(session_id, merged, today)

    if a_type == "track_from_context":
        ctx = dict(payload or session.get("last_flight_context") or {})
        if not ctx.get("origin") or not ctx.get("destination"):
            return _handle_action(session, {"type": "start_flow", "payload": {"intent": "flight_track_add"}}, today)
        ctx["needs_tracker_options"] = True
        prompt = _ask_missing_slot(session_id, "flight_track_add", ctx, today)
        return prompt or _execute_flight_track_async(session_id, ctx)

    if a_type == "refine_flight":
        base = dict(session.get("last_flight_context") or {})
        merged = {**base, **payload}
        shift = merged.pop("shift_month", None)
        if shift:
            merged = _shift_slots_month(merged, int(shift), today)
        if payload.get("trip_type") == "one_way":
            merged["trip_type"] = "one_way"
            merged.pop("trip_days", None)
            merged.pop("return_date", None)
        elif payload.get("trip_type") == "round_trip":
            if merged.get("mode") == "exact" and payload.get("trip_days") and merged.get("date"):
                try:
                    dep_dt = datetime.strptime(_parse_date(str(merged["date"]), today=today), "%Y-%m-%d")
                    merged["return_date"] = (dep_dt + timedelta(days=int(payload["trip_days"]))).strftime("%Y-%m-%d")
                except Exception:
                    pass
            elif not merged.get("trip_days") and not merged.get("return_date"):
                merged["trip_days"] = 14
        merged = _normalize_relative_slots(merged, today)
        prompt = _ask_missing_slot(session_id, "flight_search", merged, today)
        if prompt:
            return prompt
        return _execute_flight_search_async(session_id, merged, today)

    return {
        "status": "completed",
        "assistant_state": "idle",
        "message": "Unknown action. Pick a suggestion below or ask me a question.",
        "followups": _starter_chips(),
    }


def _build_web_links_card(
    links: list[dict[str, str]],
    query: str = "",
    direct_requested: bool = False,
) -> dict[str, Any]:
    """Builds a structured dashboard card displaying clickable verified URLs."""
    return {
        "type": "web_links",
        "query": query,
        "primary_label": "Direct Link" if direct_requested else "Verified Sources",
        "links": list(links[:5]),
    }


def _handle_weather_or_web(message: str, session_id: str | None = None) -> dict[str, Any]:
    city = extract_weather_city(message)
    if city:
        live_weather = fetch_live_weather(city)
        if live_weather:
            return {
                "status": "completed",
                "assistant_state": "success",
                "message": live_weather,
                "followups": [
                    {"label": f"Flights to {city.title()}", "action": {"type": "start_flow", "payload": {"intent": "flight_search", "slots": {"destination": city.title()}}}},
                    {"label": "Guided flight search", "action": {"type": "start_flow", "payload": {"intent": "flight_search"}}},
                ],
            }

    direct_req = wants_direct_link(message) or wants_browser_open(message)

    scrape_url = extract_noiro_scrape_url(message)
    if scrape_url:
        page_text = scrape_webpage(scrape_url)
        link_item = _build_scraped_link_item(scrape_url, page_text)
        if session_id:
            _SESSIONS.set_recent_links(session_id, "orion", [link_item])
        today_str = datetime.now().strftime("%B %d, %Y")
        sys_prompt = (
            f"You are a concise web summarizer. Today is {today_str}. "
            "Summarize the page content directly without <think> tags. Never invent URLs."
        )
        ans = client.chat(_format_scrape_payload(message, scrape_url, page_text), system=sys_prompt, max_tokens=500)
        clean_ans = re.sub(r"<think>.*?</think>", "", ans or "", flags=re.DOTALL).strip()
        return {
            "status": "completed",
            "assistant_state": "success",
            "message": clean_ans or f"Direct link for {link_item['title']}: {scrape_url}",
            "card": _build_web_links_card([link_item], scrape_url, True),
            "followups": _starter_chips(),
        }

    if session_id and direct_req:
        recent = _SESSIONS.get_recent_links(session_id, "orion")
        matched = match_recent_link(message, recent)
        if matched and matched.get("url"):
            ordered = [matched] + [r for r in recent if r.get("url") != matched["url"]]
            _SESSIONS.set_recent_links(session_id, "orion", ordered)
            return {
                "status": "completed",
                "assistant_state": "success",
                "message": f"Direct link for {matched.get('title') or matched.get('domain')}: {matched['url']}",
                "card": _build_web_links_card(ordered, matched.get("title", ""), True),
                "followups": _starter_chips(),
            }

    clean_q = (clean_link_search_query(message) if direct_req else message).strip() or message.strip()
    from core.noiro_tools import _filter_and_rank_search_results

    results = _filter_and_rank_search_results(clean_q, _ddg_search(clean_q, max_results=5))
    search_snippets = _format_ddg(clean_q, results)
    links = extract_links_from_search_results(results, max_links=5)
    if session_id and links:
        _SESSIONS.set_recent_links(session_id, "orion", links)
    if not search_snippets or not results:
        return {
            "status": "completed",
            "assistant_state": "idle",
            "message": f"No web results found for '{clean_q}'.",
            "followups": _starter_chips(),
        }

    today_str = datetime.now().strftime("%B %d, %Y")
    sys_prompt = (
        f"You are a real-time web search summarizer. Today is {today_str}. "
        "Summarize the answer clearly and concisely based STRICTLY on the search results. "
        "Cite only verified URLs from the results if helpful; never invent URLs. "
        "DO NOT use <think> tags. Output only the concise answer."
    )
    user_prompt = f"User Query: {message}\n\nSearch Results:\n{search_snippets}\n\nConcise Answer:"
    ans = client.chat(user_prompt, system=sys_prompt, max_tokens=600)
    clean_ans = re.sub(r"<think>.*?</think>", "", ans or "", flags=re.DOTALL).strip()
    resp: dict[str, Any] = {
        "status": "completed",
        "assistant_state": "success",
        "message": clean_ans or ans or search_snippets,
        "followups": _starter_chips(),
    }
    if links:
        resp["card"] = _build_web_links_card(links, clean_q, direct_req)
    return resp


def _noiro_followups(offline: bool = False) -> list[dict[str, Any]]:
    chips: list[dict[str, Any]] = []
    if offline:
        chips.append(
            {"label": "Retry Noiro connection", "action": {"type": "set_persona", "payload": {"persona": "noiro"}}}
        )
    else:
        chips.extend([
            {"label": "/stock NVDA", "message": "/stock NVDA"},
            {"label": "/search latest AI chip news", "message": "/search latest AI chip news"},
        ])
    chips.append(
        {"label": "Switch back to Orion", "action": {"type": "set_persona", "payload": {"persona": "orion"}}}
    )
    return chips


_BEARISH_NEWS_RE = re.compile(
    r"\b(?:fall(?:s|ing)?|drop(?:s|ped)?|declin(?:e|ed|ing)|los[et]|loss(?:es)?|risks?|charg(?:e|ed|es)|"
    r"lawsuit|illegal(?:ly)?|problem|headwind|warning|cut|downgrad(?:e|ed)|ended|threat|probe|tariff|"
    r"miss(?:ed|es)?|weak(?:er|ness)?|bearish|underweight|sell-?off|concern|investigation|fine|penalty)\b",
    re.IGNORECASE,
)
_BULLISH_NEWS_RE = re.compile(
    r"\b(?:upgrad(?:e|ed)|rall(?:y|ies)|demand|growth|beat(?:s|ing)?|surg(?:e|ed|ing)|soar(?:s|ed|ing)|"
    r"jump(?:s|ed)?|contract(?:ed|s)?|revenue|profit(?:able|ability)?|moat|bullish|buy|all in|record|"
    r"expansion|unlock|outperform|strong(?:er)?|accelerate)\b",
    re.IGNORECASE,
)


def _fmt_num(value: Any, prefix: str = "", suffix: str = "", decimals: int = 2) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "N/A"
    return f"{prefix}{float(value):.{decimals}f}{suffix}"


def _format_orion_stock_summary(stock_sym: str, data: dict[str, Any]) -> str:
    """Formats rated stock-analyzer news and dip-buy regime metrics concisely for Orion."""
    ticker = str(data.get("ticker") or stock_sym).upper().strip()
    ensemble = data.get("ensemble") if isinstance(data.get("ensemble"), dict) else {}
    qwen_syn = data.get("qwen_synthesis") if isinstance(data.get("qwen_synthesis"), dict) else {}
    exit_strat = (
        data.get("exit_strategy")
        if isinstance(data.get("exit_strategy"), dict)
        else (ensemble.get("exit_strategy") if isinstance(ensemble.get("exit_strategy"), dict) else {})
    )
    vision = data.get("vision_scores") if isinstance(data.get("vision_scores"), dict) else {}

    price_str = _fmt_num(data.get("current_price"), prefix="$", decimals=2)
    stance = str(data.get("stance") or ensemble.get("stance") or qwen_syn.get("fundamental_stance") or "N/A").strip()
    comp_score = data.get("composite_score") if data.get("composite_score") is not None else ensemble.get("composite_score")
    score_str = _fmt_num(comp_score, suffix="/100", decimals=1)

    is_dip = data.get("is_dip_regime") if data.get("is_dip_regime") is not None else ensemble.get("is_dip_regime")
    dip_active_str = "Active" if is_dip is True else ("Inactive" if is_dip is False else "N/A")
    regime_mode = str(ensemble.get("regime_mode") or data.get("regime_mode") or "N/A").strip()
    price_regime = str(ensemble.get("price_regime") or data.get("price_regime") or "N/A").strip()
    dip_legit = str(qwen_syn.get("dip_buying_legitimacy") or ensemble.get("dip_buying_legitimacy") or "N/A").strip()
    dip_support = ensemble.get("dip_support_score") if ensemble.get("dip_support_score") is not None else vision.get("dip_support_score")
    dip_support_str = _fmt_num(dip_support, suffix="/100", decimals=1)
    rsi_str = _fmt_num(data.get("rsi_14"), decimals=1)
    dd_val = data.get("drawdown_2w_pct")
    dd_str = (
        f"{float(dd_val):+.1f}%"
        if not isinstance(dd_val, bool) and isinstance(dd_val, (int, float))
        else "N/A"
    )
    exhaustion = str(data.get("exhaustion_label") or "N/A").strip()
    earnings_quality = str(qwen_syn.get("earnings_quality_regime") or ensemble.get("earnings_quality_regime") or "N/A").strip()

    trail = data.get("trailing_stop_level") if data.get("trailing_stop_level") is not None else exit_strat.get("trailing_stop_level")
    inval = data.get("hard_invalidation_level") if data.get("hard_invalidation_level") is not None else exit_strat.get("hard_invalidation_level")
    t1 = data.get("profit_target_t1") if data.get("profit_target_t1") is not None else exit_strat.get("profit_target_t1")
    t2 = data.get("profit_target_t2") if data.get("profit_target_t2") is not None else exit_strat.get("profit_target_t2")
    portfolio_action = str(
        exit_strat.get("portfolio_action") or ensemble.get("portfolio_action") or data.get("portfolio_action") or "N/A"
    ).strip()
    exec_mandate = str(exit_strat.get("execution_mandate") or "").strip()

    trail_str = _fmt_num(trail, prefix="$", decimals=2)
    inval_str = _fmt_num(inval, prefix="$", decimals=2)
    t1_str = _fmt_num(t1, prefix="$", decimals=2)
    t2_str = _fmt_num(t2, prefix="$", decimals=2)

    news_summary = str(data.get("news_summary") or qwen_syn.get("news_summary_formatted") or "").strip()
    key_catalysts = qwen_syn.get("key_catalysts") if isinstance(qwen_syn.get("key_catalysts"), list) else []
    immediate_risks = qwen_syn.get("immediate_risks") if isinstance(qwen_syn.get("immediate_risks"), list) else []
    raw_news = data.get("news") if isinstance(data.get("news"), list) else []

    sorted_news = sorted(
        [item for item in raw_news if isinstance(item, dict)],
        key=lambda item: float(item.get("potency_score") or 0.0)
        if isinstance(item.get("potency_score"), (int, float))
        else 0.0,
        reverse=True,
    )

    good_news: list[str] = []
    bad_news: list[str] = []
    neutral_news: list[str] = []
    seen_keys: set[str] = set()

    def _add_unique(bucket: list[str], text: str) -> None:
        clean = " ".join(str(text).split()).strip()
        if not clean:
            return
        norm_key = re.sub(r"[^a-z0-9]+", "", clean.lower())[:48]
        if norm_key and norm_key not in seen_keys:
            seen_keys.add(norm_key)
            bucket.append(clean)

    for r in immediate_risks:
        _add_unique(bad_news, str(r))

    for cat in key_catalysts:
        txt = str(cat).strip()
        if not txt:
            continue
        bear_hits = len(_BEARISH_NEWS_RE.findall(txt))
        bull_hits = len(_BULLISH_NEWS_RE.findall(txt))
        if bear_hits > bull_hits:
            _add_unique(bad_news, txt)
        elif bull_hits > 0:
            _add_unique(good_news, txt)
        else:
            _add_unique(neutral_news, txt)

    for item in sorted_news:
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        pub = str(item.get("publisher") or "").strip()
        snip = str(item.get("snippet") or "").strip()
        badge = str(item.get("catalyst_badge") or "").strip()
        label = f"[{badge}] {title}" if badge else title
        if pub:
            label = f"{label} ({pub})"
        if snip and snip.lower() not in title.lower():
            label = f"{label} — {snip}"
        combined = f"{title} {snip}"
        bear_hits = len(_BEARISH_NEWS_RE.findall(combined))
        bull_hits = len(_BULLISH_NEWS_RE.findall(combined))
        if bear_hits > bull_hits:
            _add_unique(bad_news, label)
        elif bull_hits > 0:
            _add_unique(good_news, label)
        else:
            _add_unique(neutral_news, label)

    if not good_news and neutral_news:
        good_news.extend(neutral_news[:2])
        neutral_news = neutral_news[2:]
    if not bad_news and neutral_news:
        bad_news.extend(neutral_news[:2])

    good_bullets = "\n".join(f"- {b}" for b in good_news[:3]) if good_news else "- No clear bullish catalysts reported in the rated feed."
    bad_bullets = "\n".join(f"- {b}" for b in bad_news[:3]) if bad_news else "- No explicit bearish headwinds flagged in the rated feed."

    mandate_line = f"\n- Execution Mandate: {exec_mandate}" if exec_mandate else ""
    fallback = (
        f"{ticker} — {price_str} | Stance: {stance} | Composite Score: {score_str}\n\n"
        f"Top Good News (Bullish Catalysts)\n"
        f"{good_bullets}\n\n"
        f"Top Bad News (Headwinds & Risks)\n"
        f"{bad_bullets}\n\n"
        f"Dip-Buy Regime\n"
        f"- Dip Regime: {dip_active_str} | Regime Mode: {regime_mode} | Price Regime: {price_regime}\n"
        f"- Dip-Buying Legitimacy: {dip_legit} | Dip Support Score: {dip_support_str}\n"
        f"- Technicals: RSI(14) {rsi_str} | 2W Drawdown {dd_str} | Exhaustion: {exhaustion} | Earnings Quality: {earnings_quality}\n"
        f"- Key Risk Levels: Trailing Stop {trail_str} | Hard Invalidation {inval_str} | Targets T1 {t1_str} / T2 {t2_str} | Action: {portfolio_action}"
        f"{mandate_line}"
    )

    rated_news_lines: list[str] = []
    for item in sorted_news[:5]:
        t = str(item.get("title") or "").strip()
        p = str(item.get("publisher") or "").strip()
        s = str(item.get("snippet") or "").strip()
        b = str(item.get("catalyst_badge") or "").strip()
        ps = item.get("potency_score")
        score_tag = f"potency={ps}" if ps is not None else ""
        meta = ", ".join(x for x in (b, p, score_tag) if x)
        rated_news_lines.append(f"- ({meta}) {t}: {s}" if meta else f"- {t}: {s}")

    sys_prompt = (
        "You are Orion's stock-analysis summarizer. "
        "Base your response STRICTLY on the Analyzer Data provided below. "
        "NEVER invent, extrapolate, or alter any news headlines, prices, percentages, levels, or metrics. "
        "DO NOT use <think> tags, numbered prefixes (no '1. Header:'), or Markdown formatting (no **bold** or * bullets; use plain text and '- ' bullets). "
        "Format concisely using these exact plain-text sections:\n"
        f"- First line: {ticker} — Price | Stance | Composite Score\n"
        "- Section 'Top Good News (Bullish Catalysts)' (1-2 concise '- ' bullets)\n"
        "- Section 'Top Bad News (Headwinds & Risks)' (1-2 concise '- ' bullets)\n"
        "- Section 'Dip-Buy Regime' (concise '- ' bullets for Dip Regime Active/Inactive, Regime Mode, Price Regime, "
        "Dip-Buying Legitimacy, Dip Support Score, RSI(14), 2W Drawdown, Exhaustion, Earnings Quality, and Key Risk Levels: "
        "Trailing Stop / Hard Invalidation / T1-T2 / Portfolio Action)."
    )
    user_prompt = (
        f"Analyzer Data for {ticker}:\n"
        f"- Price: {price_str}\n"
        f"- Stance: {stance}\n"
        f"- Composite Score: {score_str}\n"
        f"- Dip Regime Active: {dip_active_str}\n"
        f"- Regime Mode: {regime_mode}\n"
        f"- Price Regime: {price_regime}\n"
        f"- Dip-Buying Legitimacy: {dip_legit}\n"
        f"- Dip Support Score: {dip_support_str}\n"
        f"- RSI(14): {rsi_str}\n"
        f"- 2W Drawdown: {dd_str}\n"
        f"- Exhaustion: {exhaustion}\n"
        f"- Earnings Quality: {earnings_quality}\n"
        f"- Key Risk Levels: Trailing Stop {trail_str} | Hard Invalidation {inval_str} | T1 {t1_str} | T2 {t2_str} | Portfolio Action: {portfolio_action}\n"
        f"- Execution Mandate: {exec_mandate or 'N/A'}\n"
        f"- Rated Key Catalysts: {key_catalysts[:5]}\n"
        f"- Immediate Risks: {immediate_risks[:5]}\n"
        f"- News Summary:\n{news_summary[:1200]}\n"
        f"- Rated News Articles:\n" + ("\n".join(rated_news_lines) or "None")
    )

    try:
        llm_out = client.chat(user_prompt, system=sys_prompt, max_tokens=750, temperature=0.2)
    except Exception:
        return fallback

    clean_out = re.sub(r"<think>.*?</think>", "", llm_out or "", flags=re.DOTALL).strip()
    clean_out = re.sub(r"\*\*(.+?)\*\*", r"\1", clean_out)
    clean_out = re.sub(r"(?m)^\s*\*\s+", "- ", clean_out)
    low_out = clean_out.lower()
    required_markers = ("top good news", "top bad news", "dip-buy regime", ticker.lower())
    if not clean_out or not all(marker in low_out for marker in required_markers):
        return fallback
    return clean_out


def _detect_persona_switch(lower_msg: str) -> str | None:
    return detect_persona_switch(lower_msg)


def _extract_noiro_search_query(clean_msg: str) -> str | None:
    return extract_noiro_search_query(clean_msg)


def _extract_noiro_stock_symbol(clean_msg: str) -> str | None:
    return extract_noiro_stock_symbol(clean_msg)


def _handle_noiro_turn(session: dict[str, Any], clean_msg: str) -> dict[str, Any]:
    sid = session["session_id"]
    history_snapshot = list(session.get("noiro_history") or [])
    recent_links_snapshot = _SESSIONS.get_recent_links(sid, "noiro")
    direct_req = wants_direct_link(clean_msg) or wants_browser_open(clean_msg)

    stock_sym = _extract_noiro_stock_symbol(clean_msg)
    if stock_sym:
        def _run_noiro_stock(on_progress: Callable[[str], None]) -> dict[str, Any]:
            on_progress(f"Noiro: pulling read-only stock analysis for {stock_sym}...")
            raw_analysis = get_stock_analysis(stock_sym, launch_browser=False)
            on_progress(f"Noiro: synthesizing unfiltered read-out for {stock_sym}...")
            prompt = _format_stock_payload(clean_msg, stock_sym, raw_analysis)
            msgs = history_snapshot + [{"role": "user", "content": prompt}]
            try:
                mood, reply = noiro_client.chat_multi_turn(msgs)
            except NoiroOfflineError as exc:
                return {
                    "status": "completed",
                    "assistant_state": "error",
                    "persona": "noiro",
                    "mood": "irritated_sharp",
                    "message": f"Noiro is offline ({exc}). No silent cloud fallback was used.",
                    "followups": _noiro_followups(offline=True),
                }
            _SESSIONS.append_noiro_turn(
                sid, "user", build_tool_history_digest(clean_msg, f"stock:{stock_sym}", prompt)
            )
            _SESSIONS.append_noiro_turn(sid, "assistant", reply)
            stock_links = _build_stock_links(stock_sym)
            if stock_links:
                _SESSIONS.set_recent_links(sid, "noiro", stock_links)
            out: dict[str, Any] = {
                "status": "completed",
                "assistant_state": "success",
                "persona": "noiro",
                "mood": mood,
                "message": reply,
                "followups": _noiro_followups(offline=False),
            }
            if stock_links:
                out["card"] = _build_web_links_card(stock_links, f"{stock_sym} stock", direct_req)
            return out

        task_id = _TASKS.start_task(sid, f"Noiro: analyzing {stock_sym}...", _run_noiro_stock)
        return {
            "status": "running",
            "task_id": task_id,
            "assistant_state": "searching",
            "persona": "noiro",
            "latest_progress": f"Noiro: analyzing {stock_sym}...",
        }

    scrape_url = extract_noiro_scrape_url(clean_msg)
    if scrape_url:
        def _run_noiro_scrape(on_progress: Callable[[str], None]) -> dict[str, Any]:
            on_progress(f"Noiro: scraping {scrape_url}...")
            page_text = scrape_webpage(scrape_url)
            on_progress("Noiro: summarizing extracted page...")
            prompt = _format_scrape_payload(clean_msg, scrape_url, page_text)
            msgs = history_snapshot + [{"role": "user", "content": prompt}]
            try:
                mood, reply = noiro_client.chat_multi_turn(msgs)
            except NoiroOfflineError as exc:
                return {
                    "status": "completed",
                    "assistant_state": "error",
                    "persona": "noiro",
                    "mood": "irritated_sharp",
                    "message": f"Noiro is offline ({exc}). No silent cloud fallback was used.",
                    "followups": _noiro_followups(offline=True),
                }
            _SESSIONS.append_noiro_turn(
                sid, "user", build_tool_history_digest(clean_msg, f"scrape:{scrape_url}", prompt)
            )
            _SESSIONS.append_noiro_turn(sid, "assistant", reply)
            scrape_links = [_build_scraped_link_item(scrape_url, page_text)]
            _SESSIONS.set_recent_links(sid, "noiro", scrape_links)
            return {
                "status": "completed",
                "assistant_state": "success",
                "persona": "noiro",
                "mood": mood,
                "message": reply,
                "card": _build_web_links_card(scrape_links, scrape_url, True),
                "followups": _noiro_followups(offline=False),
            }

        task_id = _TASKS.start_task(sid, f"Noiro: scraping {scrape_url}...", _run_noiro_scrape)
        return {
            "status": "running",
            "task_id": task_id,
            "assistant_state": "searching",
            "persona": "noiro",
            "latest_progress": f"Noiro: scraping {scrape_url}...",
        }

    turn_links: list[dict[str, str]] = []
    user_payload, tool_label = resolve_noiro_tool_context(
        clean_msg,
        history_snapshot,
        noiro_client_obj=noiro_client,
        stock_fn=get_stock_analysis,
        ddg_search_fn=_ddg_search,
        format_ddg_fn=_format_ddg,
        scrape_fn=scrape_webpage,
        launch_browser=False,
        scrape_top_search=True,
        allow_open_browser=False,
        recent_links=recent_links_snapshot,
        links_out=turn_links,
    )

    if turn_links:
        _SESSIONS.set_recent_links(sid, "noiro", turn_links)
    elif tool_label is None and should_clear_recent_links(clean_msg, recent_links_snapshot):
        _SESSIONS.set_recent_links(sid, "noiro", [])

    msgs = history_snapshot + [{"role": "user", "content": user_payload}]
    try:
        mood, reply = noiro_client.chat_multi_turn(msgs)
    except NoiroOfflineError as exc:
        return {
            "status": "completed",
            "assistant_state": "error",
            "persona": "noiro",
            "mood": "irritated_sharp",
            "message": f"Noiro is offline ({exc}). No silent cloud fallback was used.",
            "followups": _noiro_followups(offline=True),
        }

    _SESSIONS.append_noiro_turn(sid, "user", build_tool_history_digest(clean_msg, tool_label, user_payload))
    _SESSIONS.append_noiro_turn(sid, "assistant", reply)
    if turn_links and not (tool_label or "").startswith(("link:", "stock:")):
        turn_links = rank_links_for_reply(turn_links, reply)
        _SESSIONS.set_recent_links(sid, "noiro", turn_links)
    out: dict[str, Any] = {
        "status": "completed",
        "assistant_state": "success",
        "persona": "noiro",
        "mood": mood,
        "message": reply,
        "followups": _noiro_followups(offline=False),
    }
    if turn_links:
        query_lbl = tool_label.split(":", 1)[1] if tool_label and ":" in tool_label else clean_msg
        out["card"] = _build_web_links_card(turn_links, query_lbl, direct_req)
    return out


def handle_chat(
    session_id: str = "default",
    message: str = "",
    action: dict[str, Any] | None = None,
    today: datetime | None = None,
    persona: str | None = None,
) -> dict[str, Any]:
    """Main entry point for Orion Dashboard assistant chat turns and UI actions."""
    now = (today or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    session = _SESSIONS.get_or_create(session_id)
    sid = session["session_id"]

    if persona in ("orion", "noiro") and not (action and action.get("type") == "set_persona"):
        if _SESSIONS.get_persona(sid) != persona:
            _SESSIONS.set_persona(sid, persona)

    if action and isinstance(action, dict) and action.get("type"):
        resp = _handle_action(session, action, now)
        resp.setdefault("persona", _SESSIONS.get_persona(sid))
        if resp.get("message") and resp.get("persona") == "orion":
            _SESSIONS.append_turn(sid, "assistant", resp["message"])
        return resp

    clean_msg = (message or "").strip()[:MAX_MESSAGE_LEN]
    if not clean_msg:
        cur_persona = _SESSIONS.get_persona(sid)
        if cur_persona == "noiro":
            return {
                "status": "completed",
                "assistant_state": "idle",
                "persona": "noiro",
                "mood": "polite_cold",
                "message": "Speak freely, or use `/search <query>`, `/stock <TICKER>`, or `/orion`.",
                "followups": _noiro_followups(offline=False),
            }
        return {
            "status": "completed",
            "assistant_state": "idle",
            "persona": "orion",
            "message": "Ask me about flights, flight price tracking, live weather, or the web.",
            "followups": _starter_chips(),
        }

    lower = clean_msg.lower()
    switch_target = _detect_persona_switch(lower)
    if switch_target:
        return _handle_action(session, {"type": "set_persona", "payload": {"persona": switch_target}}, now)

    if _SESSIONS.get_persona(sid) == "noiro":
        return _handle_noiro_turn(session, clean_msg)

    _SESSIONS.append_turn(sid, "user", clean_msg)
    pending = session.get("pending_flow")

    # Tier 2: Active pending flow slot handling
    if pending:
        if re.fullmatch(r"(?:cancel|stop|nevermind|never mind|reset|abort|exit)", lower):
            return _handle_action(session, {"type": "cancel_flow", "payload": {}}, now)

        awaiting = pending.get("awaiting_field")
        merged = dict(pending.get("slots") or {})
        intent = pending.get("intent", "flight_search")
        matched = False

        if awaiting == "route":
            orig, dest = _parse_route_text(clean_msg)
            if orig and dest:
                merged["origin"] = orig
                merged["destination"] = dest
                matched = True
        elif awaiting == "travel_window":
            w = _parse_travel_window_text(clean_msg, today=now)
            if w:
                merged.update(w)
                matched = True
        elif awaiting == "trip_duration":
            d = _parse_trip_duration_text(clean_msg)
            if d:
                if d.get("trip_type") == "one_way":
                    merged.pop("trip_days", None)
                merged.update(d)
                matched = True
        elif awaiting == "tracker_options":
            bag = _parse_baggage_text(clean_msg)
            days_m = re.search(r"(\d+)\s*days?", lower)
            if bag or days_m or "until" in lower:
                merged.update(bag)
                if days_m:
                    merged["end_date"] = (now + timedelta(days=max(1, min(int(days_m.group(1)), 180)))).strftime("%Y-%m-%d")
                merged["needs_tracker_options"] = False
                matched = True

        if matched:
            merged = _normalize_relative_slots(merged, now)
            prompt = _ask_missing_slot(sid, intent, merged, now)
            if prompt:
                return prompt
            return (
                _execute_flight_track_async(sid, merged)
                if intent == "flight_track_add"
                else _execute_flight_search_async(sid, merged, now)
            )

    # Tier 3: Deterministic fast commands
    m_stock_cmd = re.match(r"^/stock(?:\s+(.*))?$", clean_msg, re.IGNORECASE)
    if m_stock_cmd:
        _SESSIONS.set_pending_flow(sid, None)
        stock_arg = (m_stock_cmd.group(1) or "").strip()
        if not stock_arg:
            usage_msg = "Usage: /stock <TICKER> (e.g., /stock NVDA or /stock AAPL)"
            _SESSIONS.append_turn(sid, "assistant", usage_msg)
            return {
                "status": "completed",
                "assistant_state": "idle",
                "message": usage_msg,
                "followups": _starter_chips(),
            }

        stock_sym = _extract_noiro_stock_symbol(clean_msg)
        if not stock_sym:
            hint_msg = (
                f"Invalid ticker '{stock_arg}'. Usage: /stock <TICKER> "
                "(e.g., /stock NVDA, /stock AAPL, /stock BRK.B, or /stock BTC-USD)"
            )
            _SESSIONS.append_turn(sid, "assistant", hint_msg)
            return {
                "status": "completed",
                "assistant_state": "idle",
                "message": hint_msg,
                "followups": _starter_chips(),
            }

        direct_req = wants_direct_link(clean_msg) or wants_browser_open(clean_msg)

        def _run_orion_stock(on_progress: Callable[[str], None]) -> dict[str, Any]:
            on_progress(f"Analyzing {stock_sym}...")
            data, err_msg = fetch_stock_analysis_data(stock_sym, launch_browser=False)
            if err_msg or not data:
                return {
                    "status": "completed",
                    "assistant_state": "error",
                    "message": err_msg or f"Unable to analyze {stock_sym}.",
                    "followups": _starter_chips(),
                }

            on_progress(f"Summarizing {stock_sym} catalysts and dip-buy regime...")
            summary = _format_orion_stock_summary(stock_sym, data)
            summary = re.sub(r"<think>.*?</think>", "", summary or "", flags=re.DOTALL).strip()
            stock_links = _build_stock_links(stock_sym)
            if stock_links:
                _SESSIONS.set_recent_links(sid, "orion", stock_links)
            out: dict[str, Any] = {
                "status": "completed",
                "assistant_state": "success",
                "message": summary,
                "followups": _starter_chips(),
            }
            if stock_links:
                out["card"] = _build_web_links_card(stock_links, f"{stock_sym} stock", direct_req)
            return out

        task_id = _TASKS.start_task(sid, f"Analyzing {stock_sym}...", _run_orion_stock)
        return {
            "status": "running",
            "task_id": task_id,
            "assistant_state": "searching",
            "latest_progress": f"Analyzing {stock_sym}...",
        }

    if re.search(r"\b(what can (?:you|i) (?:do|ask|say)|help|capabilities|commands)\b", lower):
        return _handle_action(session, {"type": "show_help", "payload": {}}, now)

    if extract_weather_city(clean_msg):
        _SESSIONS.set_pending_flow(sid, None)
        resp = _handle_weather_or_web(clean_msg, session_id=sid)
        if resp.get("message"):
            _SESSIONS.append_turn(sid, "assistant", resp["message"])
        return resp

    # Flight tracker direct link / navigation requests
    if re.search(r"\b(?:flight\s+)?trackers?\b", lower) and (
        wants_direct_link(clean_msg)
        or wants_browser_open(clean_msg)
        or re.search(r"\b(?:link|url|direct)\b", lower)
    ):
        _SESSIONS.set_pending_flow(sid, None)
        active_trackers = list_flight_trackers_structured(include_expired=False)
        selected = [
            t for t in active_trackers
            if (t.get("origin") and t["origin"].lower() in lower)
            or (t.get("destination") and t["destination"].lower() in lower)
        ]
        if not selected:
            all_trackers = list_flight_trackers_structured(include_expired=True)
            matched_all = [
                t for t in all_trackers
                if (t.get("origin") and t["origin"].lower() in lower)
                or (t.get("destination") and t["destination"].lower() in lower)
            ]
            selected = matched_all or active_trackers or all_trackers[:3]

        if not selected:
            msg = "You don't have any saved flight trackers yet. Track a route first or run a flight search."
            _SESSIONS.append_turn(sid, "assistant", msg)
            return {
                "status": "completed",
                "assistant_state": "idle",
                "message": msg,
                "card": {"type": "flight_trackers", "trackers": [], "poll_status": get_poll_status()},
                "followups": _build_tracker_followups([]),
            }

        primary = selected[0]
        p_url = primary.get("best_page_url") or ""
        p_status = str(primary.get("status") or "ACTIVE")
        status_note = " (expired tracker)" if p_status != "ACTIVE" else ""
        msg = (
            f"Direct Google Flights link for {primary.get('origin')} → {primary.get('destination')}"
            f"{status_note}: {p_url}"
            if p_url
            else f"Showing your {primary.get('origin')} → {primary.get('destination')} flight tracker below."
        )
        _SESSIONS.append_turn(sid, "assistant", msg)
        return {
            "status": "completed",
            "assistant_state": "success",
            "message": msg,
            "card": {
                "type": "flight_trackers",
                "trackers": selected,
                "poll_status": get_poll_status(),
            },
            "followups": _build_tracker_followups(selected),
        }

    # Direct Google Flights link requests for a route or cached flight
    if (wants_direct_link(clean_msg) or wants_browser_open(clean_msg)) and re.search(r"\bflights?\b", lower):
        r_orig, r_dest = _parse_route_text(clean_msg)
        if not r_orig or not r_dest:
            cached_resp = _handle_action(session, {"type": "show_last_search", "payload": {}}, now)
            if cached_resp.get("card"):
                return cached_resp
        else:
            win = _parse_travel_window_text(clean_msg, today=now)
            dur = _parse_trip_duration_text(clean_msg)
            dep_date = win.get("date")
            if not dep_date and win.get("search_month"):
                bounds = _parse_month_bounds(str(win["search_month"]), today=now)
                if bounds:
                    dep_date = max(bounds[0], now).strftime("%Y-%m-%d")
            if dep_date:
                ret_date = win.get("return_date")
                if not ret_date and dur.get("trip_type") != "one_way" and dur.get("trip_days"):
                    ret_date = (
                        datetime.strptime(dep_date, "%Y-%m-%d")
                        + timedelta(days=int(dur["trip_days"]))
                    ).strftime("%Y-%m-%d")
                trip_type = dur.get("trip_type") or win.get("trip_type") or (
                    "round_trip" if ret_date else "one_way"
                )
                orig_norm, _ = _normalize_location(r_orig)
                dest_norm, _ = _normalize_location(r_dest)
                gf_url = _build_google_flights_url(
                    orig_norm or r_orig,
                    dest_norm or r_dest,
                    dep_date,
                    return_date=None if trip_type == "one_way" else ret_date,
                    trip_type=trip_type,
                    currency=DEFAULT_CURRENCY,
                )
                title_date = f"{dep_date} → {ret_date}" if ret_date else f"{dep_date}, One-way"
                link_item = {
                    "title": f"Google Flights: {orig_norm or r_orig} → {dest_norm or r_dest} ({title_date})",
                    "url": gf_url,
                    "domain": "google.ca",
                    "snippet": "Direct Google Flights link — click to inspect live airlines and booking times.",
                }
                _SESSIONS.set_recent_links(sid, "orion", [link_item])
                _SESSIONS.set_pending_flow(sid, None)
                scan_slots: dict[str, Any] = {
                    "origin": orig_norm or r_orig,
                    "destination": dest_norm or r_dest,
                    **win,
                    **dur,
                }
                msg = f"Direct Google Flights link for {orig_norm or r_orig} → {dest_norm or r_dest} ({title_date}): {gf_url}"
                _SESSIONS.append_turn(sid, "assistant", msg)
                return {
                    "status": "completed",
                    "assistant_state": "success",
                    "message": msg,
                    "card": _build_web_links_card([link_item], f"{r_orig} to {r_dest} flights", True),
                    "followups": [
                        {
                            "label": "Run live fare scan",
                            "action": {
                                "type": "start_flow",
                                "payload": {"intent": "flight_search", "slots": scan_slots},
                            },
                        },
                        *_starter_chips()[:2],
                    ],
                }

    if re.search(r"\b(list|show|view|my)\b.*\b(flight\s+)?trackers?\b", lower):
        return _handle_action(session, {"type": "list_trackers", "payload": {}}, now)

    if re.search(r"\b(poll|check|refresh)\b.*\b(flight\s+)?trackers?\b", lower):
        return _handle_action(session, {"type": "poll_trackers", "payload": {}}, now)

    if re.search(r"\b(last|previous|recent)\s+flight(\s+search)?\b", lower):
        return _handle_action(session, {"type": "show_last_search", "payload": {}}, now)

    # Contextual follow-up phrases referencing last flight search
    last_ctx = session.get("last_flight_context")
    if last_ctx:
        if re.search(r"\btrack\s+(?:this|that|it|this route)\b", lower):
            return _handle_action(session, {"type": "track_from_context", "payload": last_ctx}, now)
        bag_override = _parse_baggage_text(clean_msg)
        if bag_override and len(clean_msg.split()) <= 8:
            return _handle_action(session, {"type": "refine_flight", "payload": bag_override}, now)
        if re.search(r"\b(try|check|compare|switch(?:\s+to)?)\s+next\s+month\b", lower):
            return _handle_action(session, {"type": "refine_flight", "payload": {"shift_month": 1}}, now)
        if re.search(r"\b(switch\s+to|make\s+it|try)\s+one[- ]?way\b", lower):
            return _handle_action(session, {"type": "refine_flight", "payload": {"trip_type": "one_way"}}, now)
        dur_override = _parse_trip_duration_text(clean_msg)
        if dur_override and len(clean_msg.split()) <= 6:
            return _handle_action(session, {"type": "refine_flight", "payload": dur_override}, now)

    # Tier 4: Groq structured intent/slot routing (+ deterministic regex fallback)
    extracted = _llm_extract_intent(clean_msg, session, now)
    intent = extracted.get("intent", "web_search")
    slots = _normalize_relative_slots(extracted.get("slots") or {}, now)

    if intent == "help":
        return _handle_action(session, {"type": "show_help", "payload": {}}, now)
    if intent == "weather":
        _SESSIONS.set_pending_flow(sid, None)
        return _handle_weather_or_web(clean_msg, session_id=sid)
    if intent == "flight_track_list":
        return _handle_action(session, {"type": "list_trackers", "payload": {}}, now)
    if intent == "flight_track_poll":
        return _handle_action(session, {"type": "poll_trackers", "payload": {}}, now)
    if intent == "last_flight":
        return _handle_action(session, {"type": "show_last_search", "payload": {}}, now)
    if intent == "flight_track_cancel":
        if slots.get("origin") or slots.get("destination"):
            return _handle_action(session, {"type": "cancel_tracker", "payload": slots}, now)
        return _handle_action(session, {"type": "start_flow", "payload": {"intent": "flight_track_cancel"}}, now)

    if intent in ("flight_search", "flight_track_add"):
        # Deterministic augmentation so relative phrases like "this month" & "2 weeks" never slip
        if not slots.get("origin") or not slots.get("destination"):
            r_orig, r_dest = _parse_route_text(clean_msg)
            if r_orig and not slots.get("origin"):
                slots["origin"] = r_orig
            if r_dest and not slots.get("destination"):
                slots["destination"] = r_dest
        if not (slots.get("search_month") or slots.get("date")):
            slots.update(_parse_travel_window_text(clean_msg, today=now))
        elif not slots.get("preferred_window"):
            win_pref = _parse_travel_window_text(clean_msg, today=now).get("preferred_window")
            if win_pref:
                slots["preferred_window"] = win_pref
        if not slots.get("trip_days") and slots.get("trip_type") != "one_way":
            slots.update(_parse_trip_duration_text(clean_msg))
        if "student" not in slots and re.search(r"\bstudent\b", lower):
            slots["student"] = True
        slots = _normalize_relative_slots(slots, now)

        prompt = _ask_missing_slot(sid, intent, slots, now)
        if prompt:
            return prompt
        if intent == "flight_track_add":
            return _execute_flight_track_async(sid, slots)
        return _execute_flight_search_async(sid, slots, now)

    _SESSIONS.set_pending_flow(sid, None)
    resp = _handle_weather_or_web(clean_msg, session_id=sid)
    if resp.get("message"):
        _SESSIONS.append_turn(sid, "assistant", resp["message"])
    return resp


def get_task_status(task_id: str) -> dict[str, Any] | None:
    """Returns progress and result for an async assistant task."""
    return _TASKS.get_task(task_id)


def reset_session(session_id: str = "default") -> None:
    """Clears conversation history and pending flow for a session."""
    _SESSIONS.reset(session_id)
