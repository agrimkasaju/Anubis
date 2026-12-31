# actions/flight_providers.py
"""
Flight search providers, atomic persistence helpers, and SerpApi quota ledger.
"""

from __future__ import annotations

import calendar
import contextlib
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.parse import quote_plus, urlparse

import httpx

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

logger = logging.getLogger(__name__)


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _get_base_dir()
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from memory.config_manager import get_serpapi_settings

DEFAULT_CURRENCY = "CAD"
DEFAULT_QUOTA_PATH = BASE_DIR / "data" / "flight_api_quota.json"
DEFAULT_QUOTA_LOCK_PATH = BASE_DIR / "data" / ".flight_api_quota.lock"

_CABIN_CODE: dict[str, str] = {
    "economy": "1",
    "premium": "2",
    "business": "3",
    "first": "4",
}

_SERPAPI_CABIN_CLASS: dict[str, int] = {
    "economy": 1,
    "premium": 2,
    "business": 3,
    "first": 4,
}

_SAFE_GOOGLE_FLIGHTS_HOSTS = frozenset({
    "www.google.com",
    "google.com",
    "www.google.ca",
    "google.ca",
})

_BAGGAGE_NOTE = (
    "SerpApi filters carry-on bags only; verify checked-bag fees on the Google Flights booking link."
)


class FlightProviderError(RuntimeError):
    """Base error for flight provider failures."""


class FlightQuotaExceededError(FlightProviderError):
    """Raised when local or remote API quota limits prevent a flight search."""


class FlightAuthError(FlightProviderError):
    """Raised when flight provider authentication fails."""


def _redact_secrets(text: Any) -> str:
    """Strips api_key query parameters and Bearer tokens from error/log text."""
    raw = str(text or "")
    redacted = re.sub(r"(?i)([?&,\s\"']|^)(api_key\s*=\s*)[^\s&\"'#]+", r"\1\2[REDACTED]", raw)
    redacted = re.sub(r"(?i)(Bearer\s+)[^\s\"']+", r"\1[REDACTED]", redacted)
    return redacted


class _HttpxSecretRedactingFilter(logging.Filter):
    """Logging filter that scrubs SerpApi credentials from httpx/httpcore log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _redact_secrets(a) if isinstance(a, (str, httpx.URL)) else a
                    for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: (_redact_secrets(v) if isinstance(v, (str, httpx.URL)) else v)
                    for k, v in record.args.items()
                }
        return True


def _install_httpx_log_redaction() -> None:
    for name in ("httpx", "httpcore"):
        log = logging.getLogger(name)
        if not any(isinstance(f, _HttpxSecretRedactingFilter) for f in log.filters):
            log.addFilter(_HttpxSecretRedactingFilter())


_install_httpx_log_redaction()


@contextlib.contextmanager
def _exclusive_file_lock(lock_path: Path | None):
    if lock_path is None or fcntl is None:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _write_json_atomic_unlocked(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    payload = json.dumps(data, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def write_json_atomic(path: Path, data: Any, lock_path: Path | None = None) -> None:
    """Atomically writes JSON data using a PID/TID-unique temp file and optional flock."""
    with _exclusive_file_lock(lock_path):
        _write_json_atomic_unlocked(path, data)


def _non_negative_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed)


class FlightQuotaLedger:
    """Tracks monthly SerpApi credit consumption across interactive and background poll calls."""

    def __init__(
        self,
        quota_path: Path | None = None,
        lock_path: Path | None = None,
        monthly_limit: int | None = None,
        poll_budget_limit: int | None = None,
    ) -> None:
        settings = get_serpapi_settings()
        self.quota_path = Path(quota_path) if quota_path is not None else DEFAULT_QUOTA_PATH
        self.lock_path = Path(lock_path) if lock_path is not None else DEFAULT_QUOTA_LOCK_PATH
        self.monthly_limit = (
            max(1, int(monthly_limit))
            if monthly_limit is not None
            else int(settings["monthly_limit"])
        )
        self.poll_budget_limit = (
            max(0, int(poll_budget_limit))
            if poll_budget_limit is not None
            else int(settings["poll_budget_limit"])
        )

    @staticmethod
    def _current_month() -> str:
        return datetime.now().strftime("%Y-%m")

    @staticmethod
    def _fresh_state(
        month: str,
        *,
        poll_paused: bool = False,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        return {
            "month": month,
            "used": 0,
            "poll_used": 0,
            "interactive_used": 0,
            "by_engine": {},
            "exhausted_until_month": None,
            "poll_paused": poll_paused,
            "last_error": last_error,
            "updated_at": datetime.now().isoformat(),
        }

    def _quarantine_corrupt_unlocked(self) -> None:
        if not self.quota_path.exists():
            return
        corrupt_path = self.quota_path.with_name(
            f"{self.quota_path.name}.corrupt.{int(time.time())}"
        )
        try:
            os.replace(self.quota_path, corrupt_path)
        except OSError:
            pass

    def _load_state_unlocked(self) -> dict[str, Any]:
        current_month = self._current_month()
        if not self.quota_path.exists():
            return self._fresh_state(current_month)

        try:
            raw = json.loads(self.quota_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Corrupt flight quota ledger (%s); recovering fail-safe state.", exc)
            self._quarantine_corrupt_unlocked()
            state = self._fresh_state(
                current_month,
                poll_paused=True,
                last_error="Corrupt quota ledger recovered in fail-safe mode",
            )
            _write_json_atomic_unlocked(self.quota_path, state)
            return state

        if not isinstance(raw, dict):
            logger.warning("Invalid flight quota ledger type (%s); recovering fail-safe state.", type(raw).__name__)
            self._quarantine_corrupt_unlocked()
            state = self._fresh_state(
                current_month,
                poll_paused=True,
                last_error="Corrupt quota ledger recovered in fail-safe mode",
            )
            _write_json_atomic_unlocked(self.quota_path, state)
            return state

        if raw.get("month") != current_month:
            state = self._fresh_state(current_month)
            _write_json_atomic_unlocked(self.quota_path, state)
            return state

        raw_by_engine = raw.get("by_engine")
        by_engine: dict[str, int] = {}
        if isinstance(raw_by_engine, dict):
            for k, v in raw_by_engine.items():
                if isinstance(k, str) and k:
                    by_engine[k] = _non_negative_int(v, 0)

        exhausted_until = raw.get("exhausted_until_month")
        if not isinstance(exhausted_until, str):
            exhausted_until = None

        last_err = raw.get("last_error")
        if last_err is not None and not isinstance(last_err, str):
            last_err = str(last_err)

        updated_at = raw.get("updated_at")
        if not isinstance(updated_at, str):
            updated_at = None

        return {
            "month": current_month,
            "used": _non_negative_int(raw.get("used"), 0),
            "poll_used": _non_negative_int(raw.get("poll_used"), 0),
            "interactive_used": _non_negative_int(raw.get("interactive_used"), 0),
            "by_engine": by_engine,
            "exhausted_until_month": exhausted_until,
            "poll_paused": bool(raw.get("poll_paused", False)),
            "last_error": last_err,
            "updated_at": updated_at,
        }

    def _check_can_spend(
        self,
        state: dict[str, Any],
        credits: int,
        is_poll: bool,
    ) -> tuple[bool, str | None]:
        need = max(0, int(credits))
        current_month = state["month"]
        if state.get("exhausted_until_month") == current_month:
            return False, state.get("last_error") or f"Monthly SerpApi quota exhausted for {current_month}"

        used = int(state.get("used", 0))
        if used + need > self.monthly_limit:
            return False, f"Monthly SerpApi quota limit reached ({used}/{self.monthly_limit})"

        if is_poll:
            if state.get("poll_paused"):
                return False, state.get("last_error") or "Background flight polling is paused"
            poll_used = int(state.get("poll_used", 0))
            if poll_used + need > self.poll_budget_limit:
                return False, (
                    f"Monthly SerpApi background poll budget reached ({poll_used}/{self.poll_budget_limit})"
                )

        return True, None

    def _format_status(self, state: dict[str, Any]) -> dict[str, Any]:
        used = int(state.get("used", 0))
        poll_used = int(state.get("poll_used", 0))
        interactive_used = int(state.get("interactive_used", 0))
        current_month = state["month"]
        exhausted = (state.get("exhausted_until_month") == current_month) or (used >= self.monthly_limit)
        return {
            "month": current_month,
            "monthly_limit": self.monthly_limit,
            "poll_budget_limit": self.poll_budget_limit,
            "used": used,
            "poll_used": poll_used,
            "interactive_used": interactive_used,
            "remaining": max(0, self.monthly_limit - used),
            "poll_remaining": max(0, self.poll_budget_limit - poll_used),
            "exhausted": exhausted,
            "poll_paused": bool(state.get("poll_paused", False)),
            "last_error": state.get("last_error"),
            "by_engine": dict(state.get("by_engine") or {}),
            "updated_at": state.get("updated_at"),
        }

    def can_spend(self, credits: int = 1, is_poll: bool = False) -> tuple[bool, str | None]:
        with _exclusive_file_lock(self.lock_path):
            state = self._load_state_unlocked()
            return self._check_can_spend(state, credits, is_poll)

    def try_consume(
        self,
        engine: str,
        credits: int = 1,
        is_poll: bool = False,
    ) -> tuple[bool, str | None]:
        spend = max(1, int(credits))
        with _exclusive_file_lock(self.lock_path):
            state = self._load_state_unlocked()
            allowed, reason = self._check_can_spend(state, spend, is_poll)
            if not allowed:
                return False, reason

            state["used"] = int(state.get("used", 0)) + spend
            if is_poll:
                state["poll_used"] = int(state.get("poll_used", 0)) + spend
            else:
                state["interactive_used"] = int(state.get("interactive_used", 0)) + spend

            by_engine = state.setdefault("by_engine", {})
            by_engine[engine] = int(by_engine.get(engine, 0)) + spend
            state["updated_at"] = datetime.now().isoformat()
            _write_json_atomic_unlocked(self.quota_path, state)
            return True, None

    def refund(
        self,
        engine: str,
        credits: int = 1,
        is_poll: bool = False,
    ) -> dict[str, Any]:
        amount = max(0, int(credits))
        with _exclusive_file_lock(self.lock_path):
            state = self._load_state_unlocked()
            state["used"] = max(0, int(state.get("used", 0)) - amount)
            if is_poll:
                state["poll_used"] = max(0, int(state.get("poll_used", 0)) - amount)
            else:
                state["interactive_used"] = max(0, int(state.get("interactive_used", 0)) - amount)

            by_engine = state.setdefault("by_engine", {})
            if engine in by_engine:
                by_engine[engine] = max(0, int(by_engine.get(engine, 0)) - amount)

            state["updated_at"] = datetime.now().isoformat()
            _write_json_atomic_unlocked(self.quota_path, state)
            return self._format_status(state)

    def mark_exhausted(self, reason: str) -> dict[str, Any]:
        with _exclusive_file_lock(self.lock_path):
            state = self._load_state_unlocked()
            state["exhausted_until_month"] = state["month"]
            state["last_error"] = _redact_secrets(reason)
            state["updated_at"] = datetime.now().isoformat()
            _write_json_atomic_unlocked(self.quota_path, state)
            return self._format_status(state)

    def get_status(self) -> dict[str, Any]:
        with _exclusive_file_lock(self.lock_path):
            state = self._load_state_unlocked()
            return self._format_status(state)


def get_flight_quota_status() -> dict[str, Any]:
    return FlightQuotaLedger().get_status()


def can_spend_poll_quota(needed_credits: int = 1) -> tuple[bool, str | None]:
    return FlightQuotaLedger().can_spend(needed_credits, is_poll=True)


@runtime_checkable
class FlightProvider(Protocol):
    name: str

    def search_exact(
        self,
        origin: str,
        destination: str,
        date: str,
        return_date: str | None = None,
        passengers: int = 1,
        cabin: str = "economy",
        carry_on: int = 0,
        checked_bags: int = 0,
        airline: str | None = None,
        trip_type: str | None = None,
        currency: str = DEFAULT_CURRENCY,
        fetch_return_legs: bool = True,
        is_poll: bool = False,
    ) -> tuple[list[dict], list[dict], str, str | None]:
        ...

    def scan_range(
        self,
        origin: str,
        destination: str,
        window_start: str,
        window_end: str,
        durations: list[int | None],
        trip_type: str = "round_trip",
        passengers: int = 1,
        cabin: str = "economy",
        carry_on: int = 0,
        checked_bags: int = 0,
        airline: str | None = None,
        currency: str = DEFAULT_CURRENCY,
        on_progress: Callable[[str], None] | None = None,
        verify_best: bool = True,
        is_poll: bool = False,
        preferred_window: str | None = None,
    ) -> dict:
        ...


def _build_google_flights_url(
    origin: str,
    destination: str,
    date: str,
    return_date: str | None = None,
    passengers: int = 1,
    cabin: str = "economy",
    trip_type: str | None = None,
    currency: str = DEFAULT_CURRENCY,
) -> str:
    origin_enc = quote_plus(origin)
    destination_enc = quote_plus(destination)
    curr = (currency or DEFAULT_CURRENCY).strip().upper()
    is_one_way = (trip_type == "one_way") or (not return_date)

    if is_one_way:
        trip = f"One+way+flights+from+{origin_enc}+to+{destination_enc}+on+{date}"
    else:
        trip = f"Flights+from+{origin_enc}+to+{destination_enc}+on+{date}+returning+{return_date}"

    url = f"https://www.google.ca/travel/flights?q={trip}&curr={curr}&gl=CA&hl=en"
    if passengers > 1:
        url += f"&adults={passengers}"
    if (cabin or "economy").lower() != "economy":
        cabin_code = _CABIN_CODE.get(cabin.lower(), "1")
        url += f"&cabin={cabin_code}"
    return url


def _normalize_preferred_window_value(val: Any) -> str | None:
    if val is None or isinstance(val, bool):
        return None
    low = str(val).strip().lower()
    if low in ("beginning", "mid", "end"):
        return low
    return None


def build_price_ranges_from_daily_fares(
    daily_fares: dict[str, int],
    window_start: str,
    window_end: str,
    trip_days: int | None = None,
    preferred_window: str | None = None,
) -> list[dict[str, Any]]:
    """Slices daily_fares into 3 month-window buckets (beginning, mid, end)."""
    eff_pref = _normalize_preferred_window_value(preferred_window)
    win_start_dt = datetime.strptime(window_start, "%Y-%m-%d")
    win_end_dt = datetime.strptime(window_end, "%Y-%m-%d")

    if (win_start_dt.year, win_start_dt.month) == (win_end_dt.year, win_end_dt.month):
        year, month = win_start_dt.year, win_start_dt.month
        last_day = calendar.monthrange(year, month)[1]
        mon_abbr = calendar.month_abbr[month]
        bucket_specs = [
            ("beginning", f"Beginning ({mon_abbr} 1–10)", f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-10"),
            ("mid", f"Mid ({mon_abbr} 11–20)", f"{year:04d}-{month:02d}-11", f"{year:04d}-{month:02d}-20"),
            ("end", f"End ({mon_abbr} 21–{last_day})", f"{year:04d}-{month:02d}-21", f"{year:04d}-{month:02d}-{last_day:02d}"),
        ]
    else:
        total_days = max(1, (win_end_dt - win_start_dt).days + 1)
        if total_days >= 3:
            c1 = max(1, total_days // 3)
            c2 = max(c1 + 1, (2 * total_days) // 3)
            b_start = win_start_dt
            b_end = min(win_end_dt, win_start_dt + timedelta(days=c1 - 1))
            m_start = min(win_end_dt, b_end + timedelta(days=1))
            m_end = min(win_end_dt, win_start_dt + timedelta(days=c2 - 1))
            e_start = min(win_end_dt, m_end + timedelta(days=1))
            e_end = win_end_dt

            def _fmt_span(title: str, s: datetime, e: datetime) -> str:
                if (s.year, s.month) == (e.year, e.month):
                    return f"{title} ({s.strftime('%b')} {s.day}–{e.day})"
                return f"{title} ({s.strftime('%b')} {s.day}–{e.strftime('%b')} {e.day})"

            bucket_specs = [
                ("beginning", _fmt_span("Beginning", b_start, b_end), b_start.strftime("%Y-%m-%d"), b_end.strftime("%Y-%m-%d")),
                ("mid", _fmt_span("Mid", m_start, m_end), m_start.strftime("%Y-%m-%d"), m_end.strftime("%Y-%m-%d")),
                ("end", _fmt_span("End", e_start, e_end), e_start.strftime("%Y-%m-%d"), e_end.strftime("%Y-%m-%d")),
            ]
        else:
            year, month = win_start_dt.year, win_start_dt.month
            last_day = calendar.monthrange(year, month)[1]
            mon_abbr = calendar.month_abbr[month]
            bucket_specs = [
                ("beginning", f"Beginning ({mon_abbr} 1–10)", f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-10"),
                ("mid", f"Mid ({mon_abbr} 11–20)", f"{year:04d}-{month:02d}-11", f"{year:04d}-{month:02d}-20"),
                ("end", f"End ({mon_abbr} 21–{last_day})", f"{year:04d}-{month:02d}-21", f"{year:04d}-{month:02d}-{last_day:02d}"),
            ]

    fares = daily_fares or {}
    ranges: list[dict[str, Any]] = []
    for bucket_name, label, start_date, end_date in bucket_specs:
        matching = [(iso, price) for iso, price in fares.items() if start_date <= iso <= end_date]
        selected = bucket_name == eff_pref
        if not matching:
            ranges.append({
                "bucket": bucket_name,
                "label": label,
                "start_date": start_date,
                "end_date": end_date,
                "min_price": None,
                "max_price": None,
                "best_date": None,
                "best_return_date": None,
                "selected": selected,
            })
            continue

        best_date, min_price = min(matching, key=lambda kv: (kv[1], kv[0]))
        max_price = max(price for _, price in matching)
        best_return_date = (
            (datetime.strptime(best_date, "%Y-%m-%d") + timedelta(days=int(trip_days))).strftime("%Y-%m-%d")
            if trip_days
            else None
        )
        ranges.append({
            "bucket": bucket_name,
            "label": label,
            "start_date": start_date,
            "end_date": end_date,
            "min_price": min_price,
            "max_price": max_price,
            "best_date": best_date,
            "best_return_date": best_return_date,
            "selected": selected,
        })

    return ranges


def _pick_top_dates(daily_fares: dict[str, int], trip_days: int | None, count: int = 3) -> list[dict]:
    if not daily_fares:
        return []
    ranked = sorted(daily_fares.items(), key=lambda kv: (kv[1], kv[0]))
    selected: list[dict] = []
    for iso, price in ranked:
        dt = datetime.strptime(iso, "%Y-%m-%d")
        if selected and any(abs((dt - datetime.strptime(s["date"], "%Y-%m-%d")).days) < 3 for s in selected):
            continue
        ret_iso = (dt + timedelta(days=trip_days)).strftime("%Y-%m-%d") if trip_days else None
        selected.append({"date": iso, "return_date": ret_iso, "grid_price": price})
        if len(selected) >= count:
            break
    if len(selected) < min(count, len(ranked)):
        chosen_dates = {s["date"] for s in selected}
        for iso, price in ranked:
            if iso in chosen_dates:
                continue
            dt = datetime.strptime(iso, "%Y-%m-%d")
            ret_iso = (dt + timedelta(days=trip_days)).strftime("%Y-%m-%d") if trip_days else None
            selected.append({"date": iso, "return_date": ret_iso, "grid_price": price})
            if len(selected) >= count:
                break
    return selected


def _price_to_int(price_val: Any) -> int:
    if isinstance(price_val, bool) or price_val is None:
        return 999999
    if isinstance(price_val, (int, float)):
        val = int(round(price_val))
        return val if val > 0 else 999999
    digits = re.sub(r"[^\d]", "", str(price_val))
    return int(digits) if digits else 999999


def _parse_positive_price(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return int(round(num)) if num > 0 else None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if re.fullmatch(r"\$?\d+(?:\.\d+)?", cleaned):
            num = float(cleaned.lstrip("$"))
            return int(round(num)) if num > 0 else None
    return None


def _format_duration_minutes(total_minutes: Any) -> str:
    if isinstance(total_minutes, bool) or total_minutes is None:
        return ""
    try:
        mins = int(round(float(total_minutes)))
    except (TypeError, ValueError):
        return ""
    if mins <= 0:
        return ""
    hours, rem = divmod(mins, 60)
    if hours > 0 and rem > 0:
        return f"{hours} hr {rem} min"
    if hours > 0:
        return f"{hours} hr"
    return f"{rem} min"


def _extract_baggage_from_extensions(extensions: Any) -> tuple[int | None, int | None]:
    if not isinstance(extensions, list):
        return None, None
    carry_on: int | None = None
    checked_bags: int | None = None
    for ext in extensions:
        if not isinstance(ext, str):
            continue
        low = ext.lower()
        if "carry-on" in low or "carry on" in low:
            if "no carry-on" in low or "fee" in low:
                carry_on = 0 if carry_on is None else carry_on
            else:
                m = re.search(r"(\d+)\s+carry[- ]on", low)
                carry_on = int(m.group(1)) if m else 1
        if "checked bag" in low:
            if "no checked" in low or "no free checked" in low or "fee" in low:
                checked_bags = 0 if checked_bags is None else checked_bags
            else:
                m = re.search(r"(\d+)\s+(?:free\s+)?checked\s+bag", low)
                checked_bags = int(m.group(1)) if m else 1
    return carry_on, checked_bags


def _normalize_serpapi_flight(
    item: dict[str, Any],
    currency: str,
    is_round_trip: bool,
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    price_int = _parse_positive_price(item.get("price"))
    if price_int is None:
        return None

    flights = item.get("flights")
    if not isinstance(flights, list) or not flights or not all(isinstance(seg, dict) for seg in flights):
        return None

    stops = max(0, len(flights) - 1)

    unique_airlines: list[str] = []
    for seg in flights:
        name = seg.get("airline")
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned and cleaned not in unique_airlines:
                unique_airlines.append(cleaned)
    if len(unique_airlines) == 2:
        airline_str = f"{unique_airlines[0]} and {unique_airlines[1]}"
    else:
        airline_str = ", ".join(unique_airlines)

    first_dep = flights[0].get("departure_airport")
    last_arr = flights[-1].get("arrival_airport")
    dep_time = str(first_dep.get("time") or "").strip() if isinstance(first_dep, dict) else ""
    arr_time = str(last_arr.get("time") or "").strip() if isinstance(last_arr, dict) else ""

    arrival_date = ""
    if dep_time and arr_time:
        dep_date_match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", dep_time)
        arr_date_match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", arr_time)
        if dep_date_match and arr_date_match and arr_date_match.group(1) != dep_date_match.group(1):
            arrival_date = arr_date_match.group(1)

    duration_str = _format_duration_minutes(item.get("total_duration"))
    if not duration_str:
        seg_total = sum(
            int(seg["duration"])
            for seg in flights
            if isinstance(seg.get("duration"), (int, float)) and not isinstance(seg.get("duration"), bool)
        )
        duration_str = _format_duration_minutes(seg_total)

    layover_parts: list[str] = []
    raw_layovers = item.get("layovers")
    if isinstance(raw_layovers, list):
        for lay in raw_layovers:
            if not isinstance(lay, dict):
                continue
            dur_txt = _format_duration_minutes(lay.get("duration"))
            loc_txt = str(lay.get("name") or lay.get("id") or "").strip()
            overnight_txt = " (overnight)" if lay.get("overnight") else ""
            if dur_txt and loc_txt:
                layover_parts.append(f"{dur_txt} layover at {loc_txt}{overnight_txt}")
            elif dur_txt:
                layover_parts.append(f"{dur_txt} layover{overnight_txt}")
            elif loc_txt:
                layover_parts.append(f"Layover at {loc_txt}{overnight_txt}")

    extensions = item.get("extensions")
    carry_on, checked_bags = _extract_baggage_from_extensions(extensions)

    separate_tickets = bool(item.get("separate_tickets", False))
    if not separate_tickets and isinstance(extensions, list):
        separate_tickets = any(
            isinstance(ext, str) and "separate tickets" in ext.lower()
            for ext in extensions
        )

    dep_token = item.get("departure_token")
    token_str = dep_token.strip() if isinstance(dep_token, str) and dep_token.strip() else None

    return {
        "airline": airline_str,
        "departure": dep_time,
        "arrival": arr_time,
        "duration": duration_str,
        "stops": stops,
        "price": f"${price_int}",
        "currency": (currency or DEFAULT_CURRENCY).strip().upper(),
        "is_round_trip": bool(is_round_trip),
        "separate_tickets": separate_tickets,
        "layover": "; ".join(layover_parts),
        "arrival_date": arrival_date,
        "carry_on": carry_on,
        "checked_bags": checked_bags,
        "departure_token": token_str,
    }


def _prioritize_airline(cards: list[dict[str, Any]], airline: str | None) -> list[dict[str, Any]]:
    needle = (airline or "").strip().lower()
    if not needle or re.fullmatch(r"[a-z0-9]{2}", needle):
        return cards
    matched = [c for c in cards if needle in c.get("airline", "").lower()]
    if not matched:
        return cards
    others = [c for c in cards if needle not in c.get("airline", "").lower()]
    return matched + others


class SerpApiFlightProvider:
    """FlightProvider backed by SerpApi Google Flights and Google Flights Calendar engines."""

    name: str = "serpapi"
    ENDPOINT = "https://serpapi.com/search.json"
    _RESOLVED_AUTH_MODE: str | None = None

    def __init__(
        self,
        api_key: str,
        ledger: FlightQuotaLedger | None = None,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.ledger = ledger or FlightQuotaLedger()
        self._allow_global_auth_cache = transport is None and client is None
        if self._allow_global_auth_cache:
            self._auth_mode: str = self._RESOLVED_AUTH_MODE or "bearer"
        else:
            self._auth_mode = "bearer"
        if client is not None:
            self._client = client
            self._owns_client = False
        else:
            self._client = httpx.Client(
                timeout=httpx.Timeout(20.0, connect=5.0),
                transport=transport,
            )
            self._owns_client = True

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "SerpApiFlightProvider":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @staticmethod
    def is_safe_google_flights_url(url: str) -> bool:
        if not isinstance(url, str) or not url.strip():
            return False
        try:
            parsed = urlparse(url.strip())
        except Exception:
            return False
        if parsed.scheme != "https":
            return False
        host = (parsed.hostname or "").lower()
        if host not in _SAFE_GOOGLE_FLIGHTS_HOSTS:
            return False
        return (parsed.path or "").startswith("/travel/flights")

    def _send_http(self, clean_params: dict[str, Any], mode: str) -> httpx.Response:
        if mode == "bearer":
            return self._client.get(
                self.ENDPOINT,
                params=clean_params,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        return self._client.get(
            self.ENDPOINT,
            params={**clean_params, "api_key": self.api_key},
        )

    def _request(self, params: dict[str, Any], is_poll: bool = False) -> dict[str, Any]:
        if not self.api_key:
            raise FlightAuthError("SerpApi API key is missing.")

        clean_params = {k: v for k, v in params.items() if v is not None and k != "api_key"}
        engine = str(clean_params.get("engine") or "google_flights")

        allowed, reason = self.ledger.try_consume(engine, 1, is_poll=is_poll)
        if not allowed:
            raise FlightQuotaExceededError(reason or "SerpApi flight quota exceeded.")

        try:
            resp = self._send_http(clean_params, self._auth_mode)
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            self.ledger.refund(engine, 1, is_poll=is_poll)
            raise FlightProviderError(_redact_secrets(f"SerpApi request failed: {exc}")) from exc

        if resp.status_code in (401, 403) and self._auth_mode == "bearer":
            try:
                resp = self._send_http(clean_params, "param")
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                self.ledger.refund(engine, 1, is_poll=is_poll)
                raise FlightProviderError(_redact_secrets(f"SerpApi request failed: {exc}")) from exc
            if 200 <= resp.status_code < 400:
                self._auth_mode = "param"
                if self._allow_global_auth_cache:
                    type(self)._RESOLVED_AUTH_MODE = "param"

        if resp.status_code in (401, 403):
            self.ledger.refund(engine, 1, is_poll=is_poll)
            raise FlightAuthError(
                _redact_secrets(f"SerpApi authentication failed (HTTP {resp.status_code}).")
            )

        if resp.status_code == 429:
            self.ledger.refund(engine, 1, is_poll=is_poll)
            msg = _redact_secrets(f"SerpApi rate/quota limit exceeded (HTTP 429): {resp.text[:200]}")
            self.ledger.mark_exhausted(msg)
            raise FlightQuotaExceededError(msg)

        if resp.status_code >= 500 or resp.status_code >= 400:
            self.ledger.refund(engine, 1, is_poll=is_poll)
            raise FlightProviderError(
                _redact_secrets(f"SerpApi HTTP {resp.status_code}: {resp.text[:200]}")
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            self.ledger.refund(engine, 1, is_poll=is_poll)
            raise FlightProviderError("SerpApi returned invalid JSON.") from exc

        if not isinstance(payload, dict):
            self.ledger.refund(engine, 1, is_poll=is_poll)
            raise FlightProviderError("SerpApi returned non-object JSON payload.")

        err = payload.get("error")
        if err:
            err_str = _redact_secrets(str(err))
            err_lower = err_str.lower()
            self.ledger.refund(engine, 1, is_poll=is_poll)
            if any(kw in err_lower for kw in ("run out of searches", "quota", "limit")):
                self.ledger.mark_exhausted(err_str)
                raise FlightQuotaExceededError(err_str)
            raise FlightProviderError(err_str)

        return payload

    @staticmethod
    def _extract_cards(
        payload: dict[str, Any],
        currency: str,
        is_round_trip: bool,
        airline: str | None = None,
    ) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for bucket in ("best_flights", "other_flights"):
            items = payload.get(bucket)
            if not isinstance(items, list):
                continue
            for item in items:
                norm = _normalize_serpapi_flight(item, currency, is_round_trip)
                if norm is not None:
                    cards.append(norm)
        return _prioritize_airline(cards, airline)

    @staticmethod
    def _format_airport_param(loc: str) -> str:
        cleaned = (loc or "").strip()
        if re.fullmatch(r"[A-Za-z]{3}", cleaned):
            return cleaned.upper()
        return cleaned

    def search_exact(
        self,
        origin: str,
        destination: str,
        date: str,
        return_date: str | None = None,
        passengers: int = 1,
        cabin: str = "economy",
        carry_on: int = 0,
        checked_bags: int = 0,
        airline: str | None = None,
        trip_type: str | None = None,
        currency: str = DEFAULT_CURRENCY,
        fetch_return_legs: bool = True,
        is_poll: bool = False,
    ) -> tuple[list[dict], list[dict], str, str | None]:
        eff_currency = (currency or DEFAULT_CURRENCY).strip().upper()
        eff_trip_type = (
            "round_trip"
            if (bool(return_date) and trip_type != "one_way")
            else "one_way"
        )
        serp_type = "1" if eff_trip_type == "round_trip" else "2"
        adults = max(1, int(passengers))
        travel_class = _SERPAPI_CABIN_CLASS.get((cabin or "economy").strip().lower(), 1)
        dep_id = self._format_airport_param(origin)
        arr_id = self._format_airport_param(destination)
        if dep_id.upper() == arr_id.upper():
            raise FlightProviderError("Origin and destination cannot be the same airport.")

        params: dict[str, Any] = {
            "engine": "google_flights",
            "departure_id": dep_id,
            "arrival_id": arr_id,
            "outbound_date": date,
            "type": serp_type,
            "currency": eff_currency,
            "gl": "ca",
            "hl": "en",
            "adults": adults,
            "travel_class": travel_class,
        }
        if eff_trip_type == "round_trip" and return_date:
            params["return_date"] = return_date
        if int(carry_on) > 0:
            params["bags"] = min(int(carry_on), adults)

        airline_clean = (airline or "").strip()
        if airline_clean and re.fullmatch(r"[A-Za-z0-9]{2}", airline_clean):
            params["include_airlines"] = airline_clean.upper()

        baggage_note = _BAGGAGE_NOTE if int(checked_bags) > 0 else None

        payload = self._request(params, is_poll=is_poll)
        outbound = self._extract_cards(
            payload,
            eff_currency,
            eff_trip_type == "round_trip",
            airline=airline_clean,
        )

        search_meta = payload.get("search_metadata")
        raw_url = search_meta.get("google_flights_url") if isinstance(search_meta, dict) else None
        if isinstance(raw_url, str) and self.is_safe_google_flights_url(raw_url):
            page_url = raw_url.strip()
        else:
            page_url = _build_google_flights_url(
                origin=origin,
                destination=destination,
                date=date,
                return_date=return_date,
                passengers=adults,
                cabin=cabin,
                trip_type=eff_trip_type,
                currency=eff_currency,
            )

        returning: list[dict] = []
        if (
            eff_trip_type == "round_trip"
            and return_date
            and fetch_return_legs
            and outbound
        ):
            dep_token = next(
                (c.get("departure_token") for c in outbound if c.get("departure_token")),
                None,
            )
            if dep_token and self.ledger.can_spend(1, is_poll=is_poll)[0]:
                ret_params = {
                    "engine": "google_flights",
                    "departure_id": dep_id,
                    "arrival_id": arr_id,
                    "outbound_date": date,
                    "return_date": return_date,
                    "type": "1",
                    "currency": eff_currency,
                    "gl": "ca",
                    "hl": "en",
                    "adults": adults,
                    "travel_class": travel_class,
                    "departure_token": dep_token,
                }
                if "bags" in params:
                    ret_params["bags"] = params["bags"]
                if "include_airlines" in params:
                    ret_params["include_airlines"] = params["include_airlines"]
                ret_payload = self._request(ret_params, is_poll=is_poll)
                returning = self._extract_cards(
                    ret_payload,
                    eff_currency,
                    True,
                    airline=airline_clean,
                )

        return outbound, returning, page_url, baggage_note

    def scan_range(
        self,
        origin: str,
        destination: str,
        window_start: str,
        window_end: str,
        durations: list[int | None],
        trip_type: str = "round_trip",
        passengers: int = 1,
        cabin: str = "economy",
        carry_on: int = 0,
        checked_bags: int = 0,
        airline: str | None = None,
        currency: str = DEFAULT_CURRENCY,
        on_progress: Callable[[str], None] | None = None,
        verify_best: bool = True,
        is_poll: bool = False,
        preferred_window: str | None = None,
    ) -> dict:
        eff_currency = (currency or DEFAULT_CURRENCY).strip().upper()
        eff_trip_type = "round_trip" if trip_type == "round_trip" else "one_way"
        eff_preferred = _normalize_preferred_window_value(preferred_window)
        adults = max(1, int(passengers))
        travel_class = _SERPAPI_CABIN_CLASS.get((cabin or "economy").strip().lower(), 1)
        dep_id = self._format_airport_param(origin)
        arr_id = self._format_airport_param(destination)
        if dep_id.upper() == arr_id.upper():
            raise FlightProviderError("Origin and destination cannot be the same airport.")
        airline_clean = (airline or "").strip()

        win_start_dt = datetime.strptime(window_start, "%Y-%m-%d")
        win_end_dt = datetime.strptime(window_end, "%Y-%m-%d")

        chunks: list[tuple[datetime, datetime]] = []
        cursor = win_start_dt
        while cursor <= win_end_dt:
            chunk_end = min(win_end_dt, cursor + timedelta(days=199))
            chunks.append((cursor, chunk_end))
            cursor = chunk_end + timedelta(days=1)

        eff_durations = durations if durations else ([None] if eff_trip_type == "one_way" else [7])
        duration_results: list[dict[str, Any]] = []

        for d in eff_durations:
            dur_label = "one-way" if d is None else f"{d}-day round trip"
            daily_fares: dict[str, int] = {}

            for chunk_start_dt, chunk_end_dt in chunks:
                chunk_start = chunk_start_dt.strftime("%Y-%m-%d")
                chunk_end = chunk_end_dt.strftime("%Y-%m-%d")
                if on_progress:
                    on_progress(
                        f"[SerpApi] Scanning {dur_label} calendar {chunk_start} .. {chunk_end}..."
                    )

                is_rt_duration = d is not None and eff_trip_type == "round_trip"
                cal_params: dict[str, Any] = {
                    "engine": "google_flights_calendar",
                    "departure_id": dep_id,
                    "arrival_id": arr_id,
                    "type": "1" if is_rt_duration else "2",
                    "date_range_start": chunk_start,
                    "date_range_end": chunk_end,
                    "currency": eff_currency,
                    "gl": "ca",
                    "hl": "en",
                    "adults": adults,
                    "travel_class": travel_class,
                }
                if is_rt_duration:
                    cal_params["round_trip_days"] = int(d)
                if int(carry_on) > 0:
                    cal_params["bags"] = min(int(carry_on), adults)
                if airline_clean and re.fullmatch(r"[A-Za-z0-9]{2}", airline_clean):
                    cal_params["include_airlines"] = airline_clean.upper()

                payload = self._request(cal_params, is_poll=is_poll)
                raw_entries = payload.get("calendar")
                if not isinstance(raw_entries, list):
                    raw_entries = payload.get("prices")
                if not isinstance(raw_entries, list):
                    continue

                for entry in raw_entries:
                    if not isinstance(entry, dict) or entry.get("has_no_flights"):
                        continue
                    dep_iso = (
                        entry.get("departure")
                        or entry.get("outbound_date")
                        or entry.get("date")
                    )
                    if not isinstance(dep_iso, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dep_iso):
                        continue
                    if not (window_start <= dep_iso <= window_end):
                        continue
                    if is_rt_duration:
                        ret_iso = entry.get("return") or entry.get("return_date")
                        if isinstance(ret_iso, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ret_iso):
                            try:
                                dep_dt = datetime.strptime(dep_iso, "%Y-%m-%d")
                                ret_dt = datetime.strptime(ret_iso, "%Y-%m-%d")
                            except ValueError:
                                continue
                            if (ret_dt - dep_dt).days != int(d):
                                continue
                    price_int = _parse_positive_price(entry.get("price"))
                    if price_int is None:
                        continue
                    if dep_iso not in daily_fares or price_int < daily_fares[dep_iso]:
                        daily_fares[dep_iso] = price_int

            if not daily_fares:
                continue

            sorted_prices = sorted(daily_fares.values())
            price_min = sorted_prices[0]
            price_low_ceil = sorted_prices[min(len(sorted_prices) - 1, max(0, len(sorted_prices) // 4))]
            price_median = sorted_prices[len(sorted_prices) // 2]
            price_max = sorted_prices[-1]

            price_ranges = build_price_ranges_from_daily_fares(
                daily_fares,
                window_start,
                window_end,
                trip_days=d,
                preferred_window=eff_preferred,
            )
            selected_bucket = next(
                (b for b in price_ranges if b["bucket"] == eff_preferred and b["best_date"] is not None),
                None,
            )
            if selected_bucket is not None:
                bucket_fares = {
                    iso: p
                    for iso, p in daily_fares.items()
                    if selected_bucket["start_date"] <= iso <= selected_bucket["end_date"]
                }
                top_dates = _pick_top_dates(bucket_fares, d, count=3)
            else:
                top_dates = _pick_top_dates(daily_fares, d, count=3)

            best_entry = top_dates[0]
            price_int = best_entry["grid_price"]
            # Single-query enforcement: never call search_exact() from scan_range().
            page_url = _build_google_flights_url(
                origin=origin,
                destination=destination,
                date=best_entry["date"],
                return_date=best_entry["return_date"],
                passengers=adults,
                cabin=cabin,
                trip_type="round_trip" if d else "one_way",
                currency=eff_currency,
            )
            verified_best = {
                "date": best_entry["date"],
                "return_date": best_entry["return_date"],
                "price": f"${price_int}",
                "price_int": price_int,
                "airline": airline or "",
                "stops": 0,
                "duration": "",
                "separate_tickets": False,
                "outbound": [],
                "returning": [],
                "page_url": page_url,
            }

            duration_results.append({
                "trip_days": d,
                "daily_fares": daily_fares,
                "price_min": price_min,
                "price_low_ceiling": price_low_ceil,
                "price_median": price_median,
                "price_max": price_max,
                "top_dates": top_dates,
                "verified_best": verified_best,
                "price_ranges": price_ranges,
                "preferred_window": eff_preferred,
            })

        if duration_results:
            best_dur = min(duration_results, key=lambda x: x["verified_best"]["price_int"])
            top_price_ranges = best_dur["price_ranges"]
        else:
            top_price_ranges = build_price_ranges_from_daily_fares(
                {},
                window_start,
                window_end,
                trip_days=eff_durations[0] if eff_durations else None,
                preferred_window=eff_preferred,
            )

        result: dict[str, Any] = {
            "status": "success" if duration_results else "empty",
            "origin": origin,
            "destination": destination,
            "trip_type": eff_trip_type,
            "window_start": window_start,
            "window_end": window_end,
            "currency": eff_currency,
            "durations": duration_results,
            "price_ranges": top_price_ranges,
            "preferred_window": eff_preferred,
        }
        if int(checked_bags) > 0:
            result["baggage_note"] = _BAGGAGE_NOTE
        return result
