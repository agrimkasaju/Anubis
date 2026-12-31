# actions/flight_finder.py
from __future__ import annotations

import asyncio
import calendar
import concurrent.futures
import difflib
import json
import os
import re
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus

from config import get_travel_prefs, is_mac, is_windows
from memory.config_manager import get_serpapi_key, get_serpapi_settings
from actions.flight_discounts import format_discounts_spoken, match_flight_discounts
from actions.flight_providers import (
    FlightAuthError,
    FlightQuotaExceededError,
    SerpApiFlightProvider,
    _redact_secrets,
    build_price_ranges_from_daily_fares,
)


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR = _get_base_dir()
API_CONFIG_PATH = BASE_DIR / "config" / "api_keys.json"
LAST_SEARCH_CACHE_PATH = BASE_DIR / "data" / "last_flight_search.json"
MAX_BOOKING_HORIZON_DAYS = 329
DEFAULT_CURRENCY = "CAD"

_MONTH_MAP: dict[str, int] = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
    "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
    "ocak": 1, "şubat": 2, "mart": 3, "nisan": 4,
    "mayıs": 5, "haziran": 6, "temmuz": 7, "ağustos": 8,
    "eylül": 9, "ekim": 10, "kasım": 11, "aralık": 12,
}

_MONTH_TYPO_MAP: dict[str, int] = {
    "janurary": 1,
    "janury": 1,
    "janauary": 1,
    "febuary": 2,
    "februry": 2,
    "febraury": 2,
    "septemeber": 9,
    "septmber": 9,
    "setpember": 9,
    "septermber": 9,
    "octomber": 10,
    "octber": 10,
    "novemeber": 11,
    "novmber": 11,
    "decemeber": 12,
    "decmeber": 12,
    "deceber": 12,
}

_MONTH_FUZZY_KEYS: list[str] = [k for k in _MONTH_MAP if len(k) >= 4]

_MONTH_CANONICAL_NAMES: dict[int, str] = {
    1: "january",
    2: "february",
    3: "march",
    4: "april",
    5: "may",
    6: "june",
    7: "july",
    8: "august",
    9: "september",
    10: "october",
    11: "november",
    12: "december",
}

# Primary international gateways when user specifies a country instead of a city/airport.
_COUNTRY_GATEWAY_MAP: dict[str, tuple[str, str]] = {
    "india": ("DEL", "New Delhi"),
    "nepal": ("KTM", "Kathmandu"),
    "pakistan": ("ISB", "Islamabad"),
    "bangladesh": ("DAC", "Dhaka"),
    "sri lanka": ("CMB", "Colombo"),
    "japan": ("HND", "Tokyo"),
    "uk": ("LHR", "London"),
    "united kingdom": ("LHR", "London"),
    "england": ("LHR", "London"),
    "britain": ("LHR", "London"),
    "scotland": ("EDI", "Edinburgh"),
    "ireland": ("DUB", "Dublin"),
    "france": ("CDG", "Paris"),
    "germany": ("FRA", "Frankfurt"),
    "italy": ("FCO", "Rome"),
    "spain": ("MAD", "Madrid"),
    "portugal": ("LIS", "Lisbon"),
    "greece": ("ATH", "Athens"),
    "poland": ("WAW", "Warsaw"),
    "austria": ("VIE", "Vienna"),
    "belgium": ("BRU", "Brussels"),
    "denmark": ("CPH", "Copenhagen"),
    "norway": ("OSL", "Oslo"),
    "sweden": ("ARN", "Stockholm"),
    "finland": ("HEL", "Helsinki"),
    "iceland": ("KEF", "Reykjavik"),
    "uae": ("DXB", "Dubai"),
    "united arab emirates": ("DXB", "Dubai"),
    "qatar": ("DOH", "Doha"),
    "saudi arabia": ("RUH", "Riyadh"),
    "jordan": ("AMM", "Amman"),
    "israel": ("TLV", "Tel Aviv"),
    "egypt": ("CAI", "Cairo"),
    "morocco": ("CMN", "Casablanca"),
    "kenya": ("NBO", "Nairobi"),
    "ethiopia": ("ADD", "Addis Ababa"),
    "nigeria": ("LOS", "Lagos"),
    "south africa": ("JNB", "Johannesburg"),
    "australia": ("SYD", "Sydney"),
    "new zealand": ("AKL", "Auckland"),
    "canada": ("YYZ", "Toronto"),
    "turkey": ("IST", "Istanbul"),
    "türkiye": ("IST", "Istanbul"),
    "thailand": ("BKK", "Bangkok"),
    "vietnam": ("SGN", "Ho Chi Minh City"),
    "indonesia": ("CGK", "Jakarta"),
    "philippines": ("MNL", "Manila"),
    "malaysia": ("KUL", "Kuala Lumpur"),
    "china": ("PEK", "Beijing"),
    "taiwan": ("TPE", "Taipei"),
    "hong kong": ("HKG", "Hong Kong"),
    "south korea": ("ICN", "Seoul"),
    "korea": ("ICN", "Seoul"),
    "brazil": ("GRU", "Sao Paulo"),
    "mexico": ("MEX", "Mexico City"),
    "peru": ("LIM", "Lima"),
    "colombia": ("BOG", "Bogota"),
    "chile": ("SCL", "Santiago"),
    "argentina": ("EZE", "Buenos Aires"),
    "costa rica": ("SJO", "San Jose"),
    "cuba": ("HAV", "Havana"),
    "jamaica": ("MBJ", "Montego Bay"),
    "dominican republic": ("PUJ", "Punta Cana"),
    "netherlands": ("AMS", "Amsterdam"),
    "switzerland": ("ZRH", "Zurich"),
    "singapore": ("SIN", "Singapore"),
}

# Major city names -> primary IATA airport/metro codes for clean SerpApi & Google Flights resolution.
_CITY_AIRPORT_MAP: dict[str, tuple[str, str]] = {
    # Canada
    "calgary": ("YYC", "Calgary"),
    "ottawa": ("YOW", "Ottawa"),
    "toronto": ("YYZ", "Toronto"),
    "vancouver": ("YVR", "Vancouver"),
    "montreal": ("YUL", "Montreal"),
    "montréal": ("YUL", "Montreal"),
    "edmonton": ("YEG", "Edmonton"),
    "halifax": ("YHZ", "Halifax"),
    "winnipeg": ("YWG", "Winnipeg"),
    "quebec city": ("YQB", "Quebec City"),
    "victoria": ("YYJ", "Victoria"),
    # US
    "new york": ("JFK", "New York"),
    "los angeles": ("LAX", "Los Angeles"),
    "chicago": ("ORD", "Chicago"),
    "san francisco": ("SFO", "San Francisco"),
    "seattle": ("SEA", "Seattle"),
    "boston": ("BOS", "Boston"),
    "miami": ("MIA", "Miami"),
    "washington": ("IAD", "Washington"),
    "dallas": ("DFW", "Dallas"),
    "atlanta": ("ATL", "Atlanta"),
    "houston": ("IAH", "Houston"),
    "denver": ("DEN", "Denver"),
    "las vegas": ("LAS", "Las Vegas"),
    # Europe
    "london": ("LHR", "London"),
    "paris": ("CDG", "Paris"),
    "frankfurt": ("FRA", "Frankfurt"),
    "munich": ("MUC", "Munich"),
    "amsterdam": ("AMS", "Amsterdam"),
    "zurich": ("ZRH", "Zurich"),
    "madrid": ("MAD", "Madrid"),
    "barcelona": ("BCN", "Barcelona"),
    "rome": ("FCO", "Rome"),
    "milan": ("MXP", "Milan"),
    "vienna": ("VIE", "Vienna"),
    "dublin": ("DUB", "Dublin"),
    "istanbul": ("IST", "Istanbul"),
    # Middle East
    "dubai": ("DXB", "Dubai"),
    "abu dhabi": ("AUH", "Abu Dhabi"),
    "doha": ("DOH", "Doha"),
    # South Asia
    "kathmandu": ("KTM", "Kathmandu"),
    "new delhi": ("DEL", "New Delhi"),
    "delhi": ("DEL", "New Delhi"),
    "mumbai": ("BOM", "Mumbai"),
    "bangalore": ("BLR", "Bengaluru"),
    "bengaluru": ("BLR", "Bengaluru"),
    "chennai": ("MAA", "Chennai"),
    "hyderabad": ("HYD", "Hyderabad"),
    "kolkata": ("CCU", "Kolkata"),
    "islamabad": ("ISB", "Islamabad"),
    "karachi": ("KHI", "Karachi"),
    "lahore": ("LHE", "Lahore"),
    "dhaka": ("DAC", "Dhaka"),
    "colombo": ("CMB", "Colombo"),
    # Asia-Pacific
    "tokyo": ("HND", "Tokyo"),
    "singapore": ("SIN", "Singapore"),
    "hong kong": ("HKG", "Hong Kong"),
    "seoul": ("ICN", "Seoul"),
    "bangkok": ("BKK", "Bangkok"),
    "sydney": ("SYD", "Sydney"),
    "melbourne": ("MEL", "Melbourne"),
    "auckland": ("AKL", "Auckland"),
}

_CABIN_CODE: dict[str, str] = {
    "economy": "1",
    "premium": "2",
    "business": "3",
    "first": "4",
}

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_LAST_PROVIDER_LOCAL = threading.local()


def _normalize_location(raw: str) -> tuple[str, str | None]:
    """Resolves country-level names to gateway airport codes and known cities to IATA codes."""
    cleaned = (raw or "").strip()
    key = cleaned.lower()
    if key in _COUNTRY_GATEWAY_MAP:
        code, city = _COUNTRY_GATEWAY_MAP[key]
        return code, f"{cleaned} -> {city} ({code})"
    if key in _CITY_AIRPORT_MAP:
        code, _ = _CITY_AIRPORT_MAP[key]
        return code, None
    if re.fullmatch(r"[A-Za-z]{3}", cleaned):
        return cleaned.upper(), None
    return cleaned, None


def _safe_nonneg_int(val: Any, default: int = 0, minimum: int = 0) -> int:
    """Coerces val to an integer >= minimum, returning max(minimum, default) on invalid input."""
    if val is None or isinstance(val, bool):
        return max(minimum, default)
    try:
        if isinstance(val, str):
            cleaned = val.strip()
            if not cleaned:
                return max(minimum, default)
            parsed = int(float(cleaned)) if "." in cleaned else int(cleaned)
        else:
            parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        return max(minimum, default)
    return max(minimum, parsed)


def _safe_bool(val: Any, default: bool = False) -> bool:
    """Parses booleans from native types and common string literals."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
        return default
    return bool(val)


def _format_exception(e: Exception) -> str:
    """Formats exceptions safely with secret redaction and non-empty timeout/fallback text."""
    is_timeout = isinstance(
        e,
        (TimeoutError, concurrent.futures.TimeoutError, asyncio.TimeoutError),
    ) or "timeout" in type(e).__name__.lower()
    raw_msg = _redact_secrets(str(e)).strip()
    if is_timeout:
        return f"Request timed out: {raw_msg}" if raw_msg else "Request timed out."
    return raw_msg or type(e).__name__


def _format_baggage_summary(
    carry_on: int = 0,
    checked_bags: int = 0,
    baggage_note: str | None = None,
) -> str:
    """Returns spoken baggage phrase without falsely claiming checked bags are included when unfiltered."""
    eff_checked = 0 if baggage_note else max(0, int(checked_bags or 0))
    eff_carry = max(0, int(carry_on or 0))
    if eff_carry > 0 and eff_checked > 0:
        return f" with {eff_carry} carry-on and {eff_checked} checked bag{'s' if eff_checked > 1 else ''} included"
    if eff_carry > 0:
        return f" with {eff_carry} carry-on bag{'s' if eff_carry > 1 else ''} included"
    if eff_checked > 0:
        return f" with {eff_checked} checked bag{'s' if eff_checked > 1 else ''} included"
    return ""


def _resolve_discount_profile(student_override: bool | None) -> tuple[dict, bool]:
    profile = dict(get_travel_prefs() or {})
    if student_override is not None:
        profile["student"] = bool(student_override)
    return profile, bool(profile.get("student", False))


def _safe_replace_year(dt: datetime, year: int) -> datetime:
    try:
        return dt.replace(year=year)
    except ValueError:
        return dt.replace(year=year, day=28)


def _resolve_month_in_text(text: str) -> int | None:
    """Resolves a month number from text, preserving exact matches before typo/fuzzy matching."""
    lower = (text or "").strip().lower()
    if not lower:
        return None

    for name, month_num in sorted(_MONTH_MAP.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(name)}\b", lower):
            return month_num

    for typo, month_num in sorted(_MONTH_TYPO_MAP.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(typo)}\b", lower):
            return month_num

    for tok in re.findall(r"[a-zA-ZçğıöşüÇĞİÖŞÜ]+", lower):
        if len(tok) < 4:
            continue
        matches = difflib.get_close_matches(tok, _MONTH_FUZZY_KEYS, n=1, cutoff=0.78)
        if matches:
            return _MONTH_MAP[matches[0]]

    return None


def _normalize_month_typos(text: str) -> str:
    """Replaces misspelled month tokens with canonical English month names for date parsers."""
    def _replace_tok(match: re.Match[str]) -> str:
        tok = match.group(0)
        low = tok.lower()
        if low in _MONTH_MAP:
            return tok
        if low in _MONTH_TYPO_MAP:
            return _MONTH_CANONICAL_NAMES[_MONTH_TYPO_MAP[low]]
        if len(low) >= 4:
            matches = difflib.get_close_matches(low, _MONTH_FUZZY_KEYS, n=1, cutoff=0.78)
            if matches:
                return _MONTH_CANONICAL_NAMES[_MONTH_MAP[matches[0]]]
        return tok

    return re.sub(r"[a-zA-ZçğıöşüÇĞİÖŞÜ]+", _replace_tok, text)


def _extract_preferred_window(text: str) -> str | None:
    """Extracts a sub-month window preference ('beginning', 'mid', or 'end') from text."""
    raw = (text or "").strip().lower()
    if not raw:
        return None
    if re.search(r"\b(beginning|early|start)\b", raw):
        return "beginning"
    if re.search(r"\b(mid|middle)\b", raw):
        return "mid"
    if re.search(r"\b(near\s+end|end|late)\b", raw):
        return "end"
    return None


def _normalize_preferred_window(val: Any) -> str | None:
    """Normalizes an explicit or free-text preferred_window value to 'beginning'|'mid'|'end'|None."""
    if val is None or isinstance(val, bool):
        return None
    low = str(val).strip().lower()
    if not low:
        return None
    if low in ("beginning", "mid", "end"):
        return low
    return _extract_preferred_window(low)


def _has_specific_day(text: str) -> bool:
    """Returns True when text contains a concrete day-of-month (not just a year or YYYY-MM)."""
    s = (text or "").strip()
    if not s:
        return False
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", s):
        return True
    if re.search(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}", s):
        return True
    if re.fullmatch(r"20\d{2}-\d{1,2}", s):
        return False
    without_ym = re.sub(r"\b20\d{2}-\d{1,2}\b", "", s)
    without_year = re.sub(r"\b20\d{2}\b", "", without_ym)
    return bool(re.search(r"\b\d{1,2}(?:st|nd|rd|th)?\b", without_year, re.IGNORECASE))


def _parse_date(raw: str, today: datetime | None = None) -> str:
    raw = (raw or "").strip()
    lower = raw.lower()
    now = today or datetime.now()

    if re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
        return raw

    for fmt in ("%d/%m/%Y", "%m/%d/%Y", "%d.%m.%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass

    relative = {
        "today": now, "bugün": now,
        "tomorrow": now + timedelta(days=1),
        "yarın": now + timedelta(days=1),
    }
    for key, val in relative.items():
        if key in lower:
            return val.strftime("%Y-%m-%d")

    has_explicit_year = bool(re.search(r"\b20\d{2}\b", raw))
    cleaned = _normalize_month_typos(
        re.sub(r"(?i)\b(around|close to|about|on|for|from|to|near)\b", "", raw).strip()
    )
    try:
        from dateutil import parser as dt_parser
        dt = dt_parser.parse(cleaned, fuzzy=True, default=now.replace(hour=0, minute=0, second=0, microsecond=0))
        if not has_explicit_year and dt.date() < now.date():
            dt = _safe_replace_year(dt, dt.year + 1)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        pass

    month_num = _resolve_month_in_text(raw)
    if month_num is not None:
        day_match = re.search(r"\d{1,2}", re.sub(r"\b20\d{2}\b", "", raw))
        if day_match:
            day = min(int(day_match.group()), calendar.monthrange(now.year, month_num)[1])
            year = now.year if (month_num, day) >= (now.month, now.day) else now.year + 1
            return f"{year}-{month_num:02d}-{day:02d}"

    print(f"[FlightFinder] ⚠️ Could not parse date '{raw}' — using today.")
    return now.strftime("%Y-%m-%d")


def _parse_month_bounds(
    raw: str,
    today: datetime | None = None,
    min_dt: datetime | None = None,
) -> tuple[datetime, datetime] | None:
    """Parses a month string (e.g. 'September 2027', '2027-09', 'Jan') into (start, end) datetimes."""
    text = (raw or "").strip()
    if not text:
        return None
    now = (today or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)

    ym = re.match(r"^(20\d{2})-(\d{1,2})(?:-\d{1,2})?$", text)
    if ym:
        year, month = int(ym.group(1)), int(ym.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            start = datetime(year, month, 1)
            end = datetime(year, month, last_day)
            if end < now and year == now.year:
                year = now.year + 1
                last_day = calendar.monthrange(year, month)[1]
                start, end = datetime(year, month, 1), datetime(year, month, last_day)
            if start < now <= end:
                start = now
            return start, end

    lower = text.lower()
    year_match = re.search(r"\b(20\d{2})\b", text)
    explicit_year = int(year_match.group(1)) if year_match else None

    month_num = _resolve_month_in_text(text)
    if month_num is not None:
        if explicit_year is not None:
            year = explicit_year
        elif min_dt is not None:
            year = min_dt.year if month_num >= min_dt.month else min_dt.year + 1
        else:
            year = now.year if month_num >= now.month else now.year + 1
        last_day = calendar.monthrange(year, month_num)[1]
        start = datetime(year, month_num, 1)
        end = datetime(year, month_num, last_day)
        if end < now and year == now.year:
            year = now.year + 1
            last_day = calendar.monthrange(year, month_num)[1]
            start = datetime(year, month_num, 1)
            end = datetime(year, month_num, last_day)
        if start < now <= end:
            start = now
        return start, end

    ref = min_dt or now
    if re.search(r"\bnext\s+month\b", lower):
        year = ref.year + (1 if ref.month == 12 else 0)
        month = (ref.month % 12) + 1
        last_day = calendar.monthrange(year, month)[1]
        start = datetime(year, month, 1)
        end = datetime(year, month, last_day)
        if start < now <= end:
            start = now
        return start, end

    if re.search(r"\b(?:this|the)\s+month\b", lower):
        year, month = ref.year, ref.month
        last_day = calendar.monthrange(year, month)[1]
        start = datetime(year, month, 1)
        end = datetime(year, month, last_day)
        if start < now <= end:
            start = now
        return start, end

    return None


def _parse_trip_days(raw) -> list[int]:
    """Parses trip duration specs ('14', '2 weeks', '7, 14, 21', '1 month') into sorted unique day counts."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, int):
        return [max(1, min(raw, 180))] if raw > 0 else []
    if isinstance(raw, (list, tuple)):
        vals: list[int] = []
        for item in raw:
            vals.extend(_parse_trip_days(item))
        return sorted(set(vals))[:3]

    text = str(raw).strip().lower()
    if not text:
        return []

    results: list[int] = []
    for part in re.split(r"[,;/]+|\band\b|\bor\b", text):
        p = part.strip()
        if not p:
            continue
        m_week = re.search(r"(\d+)\s*(?:weeks?|wks?|w)\b", p)
        m_month = re.search(r"(\d+)\s*(?:months?|mos?)\b", p)
        m_day = re.search(r"(\d+)", p)
        if m_week:
            results.append(int(m_week.group(1)) * 7)
        elif m_month:
            results.append(int(m_month.group(1)) * 30)
        elif "one week" in p or p == "week":
            results.append(7)
        elif "two weeks" in p:
            results.append(14)
        elif "three weeks" in p:
            results.append(21)
        elif "one month" in p or p == "month":
            results.append(30)
        elif m_day:
            results.append(int(m_day.group(1)))

    cleaned = sorted({max(1, min(d, 180)) for d in results if d > 0})
    return cleaned[:3]


def _check_booking_horizon(
    start_dt: datetime,
    end_dt: datetime | None = None,
    today: datetime | None = None,
) -> tuple[bool, datetime | None, str | None]:
    """Validates dates against airlines' ~329-day schedule window, clamping partial overlaps."""
    now = (today or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    max_dt = now + timedelta(days=MAX_BOOKING_HORIZON_DAYS)
    max_str = max_dt.strftime("%B %d, %Y")

    if start_dt > max_dt:
        return (
            False,
            max_dt,
            f"Airline schedules on Google Flights only go out about {MAX_BOOKING_HORIZON_DAYS} days "
            f"(through {max_str}). Please pick dates on or before {max_str}.",
        )

    if end_dt is not None and end_dt > max_dt:
        return (
            True,
            max_dt,
            f"Schedules are currently only published through {max_str}, so I checked up to that date.",
        )

    return True, end_dt, None


def _resolve_search_window(params: dict, today: datetime | None = None) -> dict:
    """Classifies a flight query into 'open_browser', 'clarification_needed', 'exact', or 'range'."""
    now = (today or datetime.now()).replace(hour=0, minute=0, second=0, microsecond=0)
    action = str(params.get("action") or "").strip().lower()
    mode_raw = str(params.get("mode") or "").strip().lower()
    want_open_browser = _safe_bool(params.get("open_browser"), False) or action == "open_browser" or mode_raw == "open_browser"

    date_raw = str(params.get("date") or "").strip()
    date_end_raw = str(params.get("date_end") or "").strip()
    return_raw = str(params.get("return_date") or "").strip()
    search_month_raw = str(params.get("search_month") or "").strip()
    end_month_raw = str(params.get("end_month") or "").strip()
    trip_type_raw = str(params.get("trip_type") or "").strip().lower().replace("-", "_").replace(" ", "_")
    trip_days_list = _parse_trip_days(params.get("trip_days"))

    if mode_raw == "open_browser" or (
        want_open_browser and not any([date_raw, date_end_raw, return_raw, search_month_raw, end_month_raw])
    ):
        return {"kind": "open_browser", "trip_type": trip_type_raw or "", "date_hint": date_raw}

    if trip_type_raw in ("oneway", "one_way"):
        trip_type = "one_way"
    elif trip_type_raw in ("roundtrip", "round_trip"):
        trip_type = "round_trip"
    else:
        trip_type = ""

    # Protect against LLM putting a one-way window end into return_date.
    if trip_type == "one_way" and return_raw and not date_end_raw:
        date_end_raw = return_raw
        return_raw = ""

    preferred_window = (
        _normalize_preferred_window(params.get("preferred_window"))
        or _extract_preferred_window(search_month_raw)
        or _extract_preferred_window(date_raw)
    )

    date_is_month_range = bool(
        mode_raw != "exact"
        and date_raw
        and not _has_specific_day(date_raw)
        and (
            _extract_preferred_window(date_raw) is not None
            or _parse_month_bounds(date_raw, today=now) is not None
        )
    )

    is_range = bool(
        mode_raw == "range"
        or search_month_raw
        or end_month_raw
        or date_end_raw
        or date_is_month_range
    )

    if not is_range:
        if not date_raw:
            return {"kind": "error", "message": "Please provide a departure date or month to search, sir."}
        dep_str = _parse_date(date_raw, today=now)
        dep_dt = datetime.strptime(dep_str, "%Y-%m-%d")

        ret_str: str | None = None
        ret_dt: datetime | None = None
        if return_raw and trip_type != "one_way":
            ret_str = _parse_date(return_raw, today=now)
            ret_dt = datetime.strptime(ret_str, "%Y-%m-%d")
            if ret_dt < dep_dt:
                ret_dt = _safe_replace_year(ret_dt, dep_dt.year + 1)
                ret_str = ret_dt.strftime("%Y-%m-%d")
            effective_type = "round_trip"
        else:
            effective_type = "one_way"

        ok, max_dt, note = _check_booking_horizon(dep_dt, None, today=now)
        if not ok:
            return {"kind": "error", "message": note}
        if ret_dt is not None:
            ok_ret, max_ret_dt, _ = _check_booking_horizon(ret_dt, None, today=now)
            if not ok_ret and max_ret_dt is not None:
                return {
                    "kind": "error",
                    "message": (
                        f"Your return date ({ret_dt.strftime('%B %d, %Y')}) is beyond airlines' "
                        f"~{MAX_BOOKING_HORIZON_DAYS}-day schedule horizon (currently open through "
                        f"{max_ret_dt.strftime('%B %d, %Y')}). Try a one-way search or return on or before "
                        f"{max_ret_dt.strftime('%B %d, %Y')}."
                    ),
                }

        return {
            "kind": "exact",
            "trip_type": effective_type,
            "date": dep_str,
            "return_date": ret_str,
        }

    # Range mode: check if trip duration or one-way is clarified before hitting Google Flights.
    if trip_type != "one_way" and not trip_days_list:
        if date_raw and return_raw:
            d0 = datetime.strptime(_parse_date(date_raw, today=now), "%Y-%m-%d")
            d1 = datetime.strptime(_parse_date(return_raw, today=now), "%Y-%m-%d")
            if d1 < d0:
                d1 = _safe_replace_year(d1, d0.year + 1)
            diff = (d1 - d0).days
            if 1 <= diff <= 180:
                trip_days_list = [diff]
                trip_type = "round_trip"

    if trip_type != "one_way" and not trip_days_list:
        return {
            "kind": "clarification_needed",
            "message": (
                "[CLARIFICATION_NEEDED] Ask the user concisely before searching: do they want a "
                "one-way ticket, or a round trip—and if round trip, for how long (such as 1 week, "
                "2 weeks, 3 weeks, or 1 month)?"
            ),
        }

    # Resolve [window_start, window_end]
    if search_month_raw:
        bounds = _parse_month_bounds(search_month_raw, today=now)
        if not bounds:
            return {"kind": "error", "message": f"Could not understand the search month '{search_month_raw}'."}
        win_start, win_end = bounds
        if end_month_raw:
            end_bounds = _parse_month_bounds(end_month_raw, today=now, min_dt=win_start)
            if not end_bounds:
                return {"kind": "error", "message": f"Could not understand the end month '{end_month_raw}'."}
            win_end = end_bounds[1]
    elif date_raw:
        month_bounds = (
            _parse_month_bounds(date_raw, today=now)
            if (not date_end_raw and not _has_specific_day(date_raw))
            else None
        )
        if month_bounds is not None:
            win_start, win_end = month_bounds
            if end_month_raw:
                end_bounds = _parse_month_bounds(end_month_raw, today=now, min_dt=win_start)
                if not end_bounds:
                    return {"kind": "error", "message": f"Could not understand the end month '{end_month_raw}'."}
                win_end = end_bounds[1]
        else:
            win_start = datetime.strptime(_parse_date(date_raw, today=now), "%Y-%m-%d")
            if date_end_raw:
                win_end = datetime.strptime(_parse_date(date_end_raw, today=now), "%Y-%m-%d")
                if win_end < win_start and not re.search(r"\b20\d{2}\b", date_end_raw):
                    win_end = _safe_replace_year(win_end, win_start.year + 1)
            elif end_month_raw:
                end_bounds = _parse_month_bounds(end_month_raw, today=now, min_dt=win_start)
                win_end = end_bounds[1] if end_bounds else win_start + timedelta(days=30)
            elif win_start.day == 1:
                last_day = calendar.monthrange(win_start.year, win_start.month)[1]
                win_end = datetime(win_start.year, win_start.month, last_day)
            else:
                win_end = win_start + timedelta(days=30)
    else:
        return {"kind": "error", "message": "Please specify a starting date or month for the flexible search."}

    if win_end < now:
        if win_end.year == now.year:
            win_start = _safe_replace_year(win_start, now.year + 1)
            win_end = _safe_replace_year(win_end, now.year + 1)
        else:
            return {
                "kind": "error",
                "message": (
                    f"The requested travel window ({win_start.strftime('%Y-%m-%d')} to "
                    f"{win_end.strftime('%Y-%m-%d')}) is in the past."
                ),
            }
    if win_start < now:
        win_start = now
    if win_end < win_start:
        win_end = win_start

    ok, clamped_end, horizon_note = _check_booking_horizon(win_start, win_end, today=now)
    if not ok:
        return {"kind": "error", "message": horizon_note}
    if clamped_end is not None:
        win_end = clamped_end

    effective_type = "one_way" if trip_type == "one_way" else "round_trip"
    durations: list[int | None] = [None] if effective_type == "one_way" else list(trip_days_list)

    return {
        "kind": "range",
        "trip_type": effective_type,
        "window_start": win_start.strftime("%Y-%m-%d"),
        "window_end": win_end.strftime("%Y-%m-%d"),
        "durations": durations,
        "horizon_note": horizon_note,
        "preferred_window": preferred_window,
    }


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
    if cabin.lower() != "economy":
        cabin_code = _CABIN_CODE.get(cabin.lower(), "1")
        url += f"&cabin={cabin_code}"
    return url


def _parse_flight_card(aria: str, raw_text: str) -> dict:
    flight = {
        "airline": "",
        "departure": "",
        "arrival": "",
        "duration": "",
        "stops": 0,
        "price": "",
        "currency": DEFAULT_CURRENCY,
        "is_round_trip": False,
        "separate_tickets": False,
        "layover": "",
        "arrival_date": "",
        "carry_on": None,
        "checked_bags": None,
    }

    combined = (aria + " " + raw_text).lower()
    if "separate tickets" in combined:
        flight["separate_tickets"] = True
    if "round trip" in combined:
        flight["is_round_trip"] = True

    if aria:
        pm = re.search(r"From\s+(\d[\d,]*)\s+([A-Za-z]+)\s+dollars", aria, re.IGNORECASE)
        if pm:
            flight["price"] = f"${pm.group(1)}"
            curr = pm.group(2).upper()
            flight["currency"] = "CAD" if "CANADIAN" in curr else "USD"
        else:
            pm2 = re.search(r"(?:CA|US)?[$€£](\d[\d,]*)", aria)
            if pm2:
                flight["price"] = f"${pm2.group(1)}"

        am = re.search(r"(Nonstop|\d+\s+stops?)\s+flight with\s+([^.]+?)(?:\.|$)", aria, re.IGNORECASE)
        if am:
            stops_str = am.group(1)
            flight["stops"] = 0 if "nonstop" in stops_str.lower() else int(re.search(r"\d+", stops_str).group())
            flight["airline"] = am.group(2).strip()

        dm = re.search(r"Leaves\s+.*?\s+at\s+(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm))", aria)
        if dm:
            flight["departure"] = dm.group(1).strip()
        arm = re.search(
            r"arrives\s+.*?\s+at\s+(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm))(?:\s+on\s+([A-Za-z]+,\s+[A-Za-z]+\s+\d+))?",
            aria,
        )
        if arm:
            flight["arrival"] = arm.group(1).strip()
            if arm.group(2):
                flight["arrival_date"] = arm.group(2).strip()

        durm = re.search(r"Total duration\s+([^.]+?)(?:\.|$)", aria)
        if durm:
            flight["duration"] = durm.group(1).strip()

        laym = re.findall(r"(\d+\s*hr(?:\s*\d+\s*min)?\s*layover\s+at\s+[^.]+)", aria, re.IGNORECASE)
        if laym:
            flight["layover"] = "; ".join(laym)

        carry = re.search(r"(\d+)\s+carry-on\s+bag", aria, re.IGNORECASE)
        checked = re.search(r"(\d+)\s+checked\s+bag", aria, re.IGNORECASE)
        if carry:
            flight["carry_on"] = int(carry.group(1))
        if checked:
            flight["checked_bags"] = int(checked.group(1))

    if not flight["departure"] or not flight["airline"]:
        time_m = re.search(
            r"(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm))\s*[–\-—]\s*(\d{1,2}:\d{2}\s*(?:AM|PM|am|pm)(?:\+\d+)?)",
            raw_text,
        )
        if time_m:
            flight["departure"] = flight["departure"] or time_m.group(1).strip()
            flight["arrival"] = flight["arrival"] or time_m.group(2).strip()

        dur_m = re.search(r"(\d+\s*h[r]?\s*(?:\d+\s*m(?:in)?)?)", raw_text)
        if dur_m:
            flight["duration"] = flight["duration"] or dur_m.group(1).strip()

        stops_m = re.search(r"(Nonstop|\d+\s*stop[s]?)", raw_text, re.IGNORECASE)
        if stops_m:
            flight["stops"] = 0 if "nonstop" in stops_m.group(1).lower() else int(re.search(r"\d+", stops_m.group(1)).group())

        price_m = re.search(r"(?:CA|US)?(\$\d[\d,]*)", raw_text)
        if price_m:
            flight["price"] = flight["price"] or price_m.group(1).strip()

    return flight


def _price_str_to_int(price_val: str | int | float | None) -> int:
    digits = re.sub(r"[^\d]", "", str(price_val or ""))
    return int(digits) if digits else 999999


async def _apply_bag_filters(page, carry_on: int = 0, checked_bags: int = 0) -> None:
    if carry_on <= 0 and checked_bags <= 0:
        return

    btn = None
    for _ in range(10):
        btn = await page.query_selector('button[aria-label*="Bags"]')
        if btn and await btn.is_visible():
            break
        await asyncio.sleep(0.5)

    if not btn:
        print("[FlightFinder] ⚠️ Bags filter button not found.")
        return

    print(f"[FlightFinder] 🧳 Applying bag filters: {carry_on} carry-on, {checked_bags} checked bag(s)...")
    await btn.click()
    await asyncio.sleep(0.5)

    if carry_on > 0:
        add_carry = await page.query_selector('button[aria-label="Add carry-on bag"]')
        for _ in range(carry_on):
            if add_carry:
                await add_carry.click()
                await asyncio.sleep(0.3)

    if checked_bags > 0:
        add_checked = await page.query_selector('button[aria-label="Add checked bag"]')
        for _ in range(checked_bags):
            if add_checked:
                await add_checked.click()
                await asyncio.sleep(0.3)

    done_clicked = False
    for db in await page.query_selector_all('button:has-text("Done")'):
        if await db.is_visible():
            await db.click()
            done_clicked = True
            break
    if not done_clicked:
        await page.keyboard.press("Escape")
    await asyncio.sleep(1.5)


async def _wait_for_flight_cards(page, timeout: int = 25, label: str = "flights") -> list:
    """
    Waits for Google Flights search cards (li.pIav2d) to render.
    Fast-fails on Explore redirects and anti-bot gates, and handles Reload banners.
    """
    reloads_clicked = 0
    hard_reload_done = False

    try:
        consent = await page.query_selector('button:has-text("Reject all"), button:has-text("Accept all")')
        if consent and await consent.is_visible():
            await consent.click()
            await asyncio.sleep(1.0)
    except Exception:
        pass

    for i in range(int(timeout * 2)):
        current_url = page.url or ""
        if "/travel/explore" in current_url:
            print(f"[FlightFinder] ⚡ Redirected to Explore page for {label}; aborting card wait.")
            return []
        if any(gate in current_url for gate in ("/sgsync", "/sorry/", "accounts.google.com", "/consent")):
            print(f"[FlightFinder] ⚠️ Gate URL: {current_url.split('?')[0]}")
            raise RuntimeError("Google Flights presented a traffic or session verification gate; please try again later.")

        cards = await page.query_selector_all("li.pIav2d")
        if cards:
            return cards

        reload_btn = await page.query_selector(
            'button:has-text("Reload"), div[role="button"]:has-text("Reload"), [aria-label*="Reload"]'
        )
        if reload_btn and await reload_btn.is_visible():
            reloads_clicked += 1
            if reloads_clicked >= 2 and not hard_reload_done:
                print(f"[FlightFinder] 🔄 Multiple reload buttons during {label}. Reloading page...")
                try:
                    hard_reload_done = True
                    await page.reload(wait_until="domcontentloaded")
                    await asyncio.sleep(2.0)
                    continue
                except Exception as re_err:
                    print(f"[FlightFinder] ⚠️ Page reload failed: {re_err}")

            print(f"[FlightFinder] 🔄 Clicking Reload during {label} (attempt {reloads_clicked})...")
            try:
                await reload_btn.click()
                await asyncio.sleep(2.0)
                continue
            except Exception as e:
                print(f"[FlightFinder] ⚠️ Error clicking reload: {e}")

        if i >= 6:
            try:
                txt = await page.inner_text("body")
                lower_txt = txt.lower()
                if "unusual traffic" in lower_txt or "verify you are human" in lower_txt:
                    raise RuntimeError("Google Flights presented a verification gate; please try again later.")
                if ("no flights found" in lower_txt or "no matching flights" in lower_txt) and "oops" not in lower_txt:
                    print(f"[FlightFinder] ℹ️ Google Flights returned no matching flights for {label}.")
                    return []
                if i >= 8:
                    is_bare_landing = (
                        "/travel/flights" in current_url
                        and "q=" not in current_url
                        and "tfs=" not in current_url
                    )
                    is_empty_landing_text = (
                        "where to?" in lower_txt
                        and not any(
                            k in lower_txt
                            for k in ("departing flights", "best flights", "other flights", "returning flights")
                        )
                    )
                    if is_bare_landing or is_empty_landing_text:
                        raise RuntimeError(
                            "Google Flights returned an empty landing page (headless/session gate)."
                        )
            except RuntimeError:
                raise
            except Exception:
                pass

        await asyncio.sleep(0.5)

    print(f"[FlightFinder] ⚠️ Timed out waiting for {label} after {timeout} seconds.")
    return []


async def _ensure_trip_type_ui(page, trip_type: str) -> None:
    """Verifies the Google Flights ticket-type dropdown matches the requested trip_type."""
    if trip_type != "one_way":
        return
    try:
        combo = await page.query_selector('[aria-label*="Change ticket type"], div[role="combobox"]')
        if not combo:
            return
        txt = (await combo.inner_text() or "").strip().lower()
        if "one way" in txt:
            return
        print(f"[FlightFinder] 🔀 Switching Google Flights ticket type from '{txt}' to 'One way'...")
        await combo.click()
        await asyncio.sleep(0.4)
        opt = await page.query_selector('li:has-text("One way"), [role="option"]:has-text("One way")')
        if opt:
            await opt.click()
            await asyncio.sleep(1.5)
    except Exception as e:
        print(f"[FlightFinder] ⚠️ Could not enforce One way dropdown: {e}")


class _HeadlessFlightRunner:
    """Thread-safe warm headless Chromium runner with 90s idle auto-close."""

    # ponytail: single background browser lock serializes Playwright context ops; idle timer frees RAM after 90s.
    def __init__(self, idle_seconds: float = 90.0):
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._pw = None
        self._browser = None
        self._idle_timer: threading.Timer | None = None
        self._idle_seconds = idle_seconds

    def _ensure_loop(self) -> None:
        if self._thread and self._thread.is_alive() and self._loop:
            return
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="FlightBrowserRunner")
        self._thread.start()
        self._ready.wait(timeout=15)

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    async def _get_browser(self):
        if self._browser is not None and self._browser.is_connected():
            return self._browser
        from playwright.async_api import async_playwright

        default_browsers_dir = BASE_DIR / ".playwright-browsers"
        if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and default_browsers_dir.exists():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(default_browsers_dir)

        if self._pw is None:
            self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        return self._browser

    async def _close_browser(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None

    def _schedule_idle_close(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        self._idle_timer = threading.Timer(self._idle_seconds, self.close_idle)
        self._idle_timer.daemon = True
        self._idle_timer.start()

    def close_idle(self) -> None:
        if not self._lock.acquire(blocking=False):
            self._schedule_idle_close()
            return
        try:
            if self._loop and self._loop.is_running() and (self._browser is not None or self._pw is not None):
                fut = asyncio.run_coroutine_threadsafe(self._close_browser(), self._loop)
                fut.result(timeout=10)
        except Exception:
            pass
        finally:
            self._lock.release()

    def run_with_context(self, coro_fn, timeout: int = 90):
        with self._lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            self._ensure_loop()

            async def _runner():
                browser = await self._get_browser()
                context = await browser.new_context(
                    user_agent=_USER_AGENT,
                    viewport={"width": 1280, "height": 900},
                    locale="en-CA",
                )
                page = await context.new_page()
                try:
                    return await coro_fn(page)
                finally:
                    try:
                        await context.close()
                    except Exception:
                        pass

            try:
                fut = asyncio.run_coroutine_threadsafe(_runner(), self._loop)
                return fut.result(timeout=timeout)
            finally:
                self._schedule_idle_close()


_RUNNER = _HeadlessFlightRunner()


async def _extract_all_cards(page) -> list[tuple[int, dict]]:
    """Extracts and parses all rendered Google Flights li.pIav2d cards in one DOM pass."""
    raw_items = await page.evaluate(
        """() => Array.from(document.querySelectorAll("li.pIav2d")).map((c, idx) => {
            const link = c.querySelector("div.JMc5Xc");
            return {
                idx: idx,
                aria: link ? (link.getAttribute("aria-label") || "") : "",
                txt: c.innerText || "",
                has_link: Boolean(link)
            };
        })"""
    )
    entries: list[tuple[int, dict]] = []
    for item in raw_items or []:
        parsed = _parse_flight_card(item.get("aria", ""), item.get("txt", ""))
        if (parsed.get("airline") or parsed.get("price")) and item.get("has_link", True):
            entries.append((int(item["idx"]), parsed))
    return entries


async def _scrape_cards_on_page(
    page,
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
) -> tuple[list[dict], list[dict], str]:
    eff_type = trip_type or ("round_trip" if return_date else "one_way")
    url = _build_google_flights_url(
        origin, destination, date, return_date, passengers, cabin, trip_type=eff_type, currency=currency
    )
    print(f"[FlightFinder] 🌐 Navigating ({eff_type}): {url}")
    await page.goto(url, wait_until="domcontentloaded", timeout=25000)

    cards = await _wait_for_flight_cards(page, timeout=22, label="outbound flights (initial)")
    await _ensure_trip_type_ui(page, eff_type)
    if eff_type == "one_way" and not cards:
        cards = await _wait_for_flight_cards(page, timeout=12, label="outbound flights (one-way)")

    if carry_on > 0 or checked_bags > 0:
        await _apply_bag_filters(page, carry_on, checked_bags)
        cards = await _wait_for_flight_cards(page, timeout=20, label="outbound flights (with bags)")

    out_entries = await _extract_all_cards(page)
    if not out_entries:
        return [], [], page.url

    priced_entries = [ce for ce in out_entries if _price_str_to_int(ce[1].get("price")) < 999999]
    if airline and priced_entries:
        air_low = airline.strip().lower()
        pref_entries = [ce for ce in priced_entries if air_low in ce[1].get("airline", "").lower()]
        if pref_entries:
            priced_entries = pref_entries

    chosen_entry = (
        min(priced_entries, key=lambda ce: _price_str_to_int(ce[1].get("price")))
        if priced_entries
        else out_entries[0]
    )
    chosen_dom_idx, chosen_parsed = chosen_entry

    others_sorted = sorted(
        [f for idx, f in out_entries if idx != chosen_dom_idx],
        key=lambda f: _price_str_to_int(f.get("price")),
    )
    outbound: list[dict] = [chosen_parsed] + others_sorted[:7]

    returning: list[dict] = []
    if eff_type == "round_trip" and return_date and chosen_dom_idx < len(out_entries):
        transitioned = False
        for attempt in range(2):
            try:
                chosen_loc = page.locator("li.pIav2d").nth(chosen_dom_idx).locator("div.JMc5Xc").first
                await chosen_loc.scroll_into_view_if_needed(timeout=4000)
                await chosen_loc.click(position={"x": 80, "y": 25}, timeout=4000)
            except Exception:
                fresh_cards = await page.query_selector_all("li.pIav2d")
                if chosen_dom_idx < len(fresh_cards):
                    chosen_link = await fresh_cards[chosen_dom_idx].query_selector("div.JMc5Xc")
                    if chosen_link:
                        await page.evaluate("(el) => el.click()", chosen_link)

            for _ in range(16):
                await asyncio.sleep(0.25)
                try:
                    body_low = (await page.inner_text("body") or "").lower()
                    if "returning flight" in body_low:
                        transitioned = True
                        break
                except Exception:
                    pass
            if transitioned:
                break

        if transitioned:
            await asyncio.sleep(0.3)
            await _wait_for_flight_cards(page, timeout=22, label="return flights")
            ret_entries = await _extract_all_cards(page)
            ret_sorted = sorted(
                [f for _, f in ret_entries],
                key=lambda f: _price_str_to_int(f.get("price")),
            )
            returning = ret_sorted[:8]

    if airline and outbound:
        air_low = airline.strip().lower()
        matched = [f for f in outbound if air_low in f.get("airline", "").lower()]
        others = [f for f in outbound if air_low not in f.get("airline", "").lower()]
        if matched:
            outbound = matched + others

    return outbound, returning, page.url


def scrape_flights_headless(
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
) -> tuple[list[dict], list[dict], str]:
    return _RUNNER.run_with_context(
        lambda page: _scrape_cards_on_page(
            page,
            origin=origin,
            destination=destination,
            date=date,
            return_date=return_date,
            passengers=passengers,
            cabin=cabin,
            carry_on=carry_on,
            checked_bags=checked_bags,
            airline=airline,
            trip_type=trip_type,
            currency=currency,
        ),
        timeout=90,
    )


def search_flights(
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
    """Dispatches exact flight search to SerpApi primary or Playwright fallback."""
    norm_origin, _ = _normalize_location(origin)
    norm_dest, _ = _normalize_location(destination)
    api_key = get_serpapi_key()
    settings = get_serpapi_settings()

    if api_key:
        try:
            with SerpApiFlightProvider(api_key) as provider:
                out, ret, url, baggage_note = provider.search_exact(
                    origin=norm_origin,
                    destination=norm_dest,
                    date=date,
                    return_date=return_date,
                    passengers=passengers,
                    cabin=cabin,
                    carry_on=carry_on,
                    checked_bags=checked_bags,
                    airline=airline,
                    trip_type=trip_type,
                    currency=currency,
                    fetch_return_legs=fetch_return_legs,
                    is_poll=is_poll,
                )
            _LAST_PROVIDER_LOCAL.provider = "serpapi"
            return out, ret, url, baggage_note
        except (FlightQuotaExceededError, FlightAuthError):
            if not settings.get("allow_playwright_fallback"):
                raise

    out, ret, url = scrape_flights_headless(
        origin=norm_origin,
        destination=norm_dest,
        date=date,
        return_date=return_date,
        passengers=passengers,
        cabin=cabin,
        carry_on=carry_on,
        checked_bags=checked_bags,
        airline=airline,
        trip_type=trip_type,
        currency=currency,
    )
    _LAST_PROVIDER_LOCAL.provider = "playwright"
    return out, ret, url, None


def _month_anchor_dates(win_start: datetime, win_end: datetime) -> list[datetime]:
    """Partitions [win_start, win_end] into 2-month block anchors (each calendar view shows M & M+1)."""
    anchors: list[datetime] = []
    year, month = win_start.year, win_start.month
    first_block = True
    while (year, month) <= (win_end.year, win_end.month):
        anchor = win_start if first_block else datetime(year, month, 1)
        anchors.append(anchor)
        first_block = False
        month += 2
        if month > 12:
            month -= 12
            year += 1
    return anchors


async def _extract_calendar_prices_for_anchor(
    page,
    origin: str,
    destination: str,
    anchor_dt: datetime,
    trip_days: int | None,
    trip_type: str,
    passengers: int,
    cabin: str,
    carry_on: int,
    checked_bags: int,
    currency: str,
    win_start: datetime,
    win_end: datetime,
) -> dict[str, int]:
    anchor_str = anchor_dt.strftime("%Y-%m-%d")
    ret_str = (anchor_dt + timedelta(days=trip_days)).strftime("%Y-%m-%d") if (trip_type == "round_trip" and trip_days) else None
    url = _build_google_flights_url(
        origin, destination, anchor_str, ret_str, passengers, cabin, trip_type=trip_type, currency=currency
    )
    print(f"[FlightFinder] 🗓️ Scanning calendar anchor {anchor_str} ({trip_type}, {trip_days or 0}d): {url}")
    await page.goto(url, wait_until="domcontentloaded", timeout=25000)
    await _wait_for_flight_cards(page, timeout=16, label=f"calendar anchor {anchor_str}")
    await _ensure_trip_type_ui(page, trip_type)

    if carry_on > 0 or checked_bags > 0:
        await _apply_bag_filters(page, carry_on, checked_bags)

    daily_fares: dict[str, int] = {}
    for attempt in range(2):
        dep_input = await page.query_selector('input[aria-label*="Departure"], input[placeholder*="Departure"]')
        if not dep_input:
            break
        await dep_input.click()
        await asyncio.sleep(2.4 if attempt == 0 else 3.0)
        raw_cells = await page.evaluate(
            """() => {
                return Array.from(document.querySelectorAll("[data-iso]")).map(el => ({
                    iso: el.getAttribute("data-iso") || "",
                    txt: (el.innerText || "").replace(/\\s+/g, " ").trim()
                }));
            }"""
        )
        for cell in raw_cells:
            iso = cell.get("iso", "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", iso):
                continue
            pm = re.search(r"(?:CA|US)?[$€£]\s*(\d[\d,]*)", cell.get("txt", ""))
            if not pm:
                continue
            dt = datetime.strptime(iso, "%Y-%m-%d")
            if win_start <= dt <= win_end:
                price_int = int(pm.group(1).replace(",", ""))
                if iso not in daily_fares or price_int < daily_fares[iso]:
                    daily_fares[iso] = price_int
        if daily_fares:
            break
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.4)

    try:
        await page.keyboard.press("Escape")
    except Exception:
        pass
    return daily_fares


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


async def _scan_flexible_range_on_page(
    page,
    origin: str,
    destination: str,
    window_start: str,
    window_end: str,
    durations: list[int | None],
    trip_type: str,
    passengers: int = 1,
    cabin: str = "economy",
    carry_on: int = 0,
    checked_bags: int = 0,
    airline: str | None = None,
    currency: str = DEFAULT_CURRENCY,
    on_progress: Callable[[str], None] | None = None,
    preferred_window: str | None = None,
) -> dict:
    eff_preferred = _normalize_preferred_window(preferred_window)
    win_start = datetime.strptime(window_start, "%Y-%m-%d")
    win_end = datetime.strptime(window_end, "%Y-%m-%d")
    anchors = _month_anchor_dates(win_start, win_end)

    duration_results: list[dict] = []
    for d in durations:
        dur_label = "one-way" if d is None else f"{d}-day round trip"
        daily_fares: dict[str, int] = {}

        for anchor in anchors:
            if on_progress:
                on_progress(f"[FlightFinder] Scanning {dur_label} fares around {anchor.strftime('%b %Y')}...")
            chunk_fares = await _extract_calendar_prices_for_anchor(
                page,
                origin=origin,
                destination=destination,
                anchor_dt=anchor,
                trip_days=d,
                trip_type=trip_type,
                passengers=passengers,
                cabin=cabin,
                carry_on=carry_on,
                checked_bags=checked_bags,
                currency=currency,
                win_start=win_start,
                win_end=win_end,
            )
            for k, v in chunk_fares.items():
                if k not in daily_fares or v < daily_fares[k]:
                    daily_fares[k] = v

        # Fallback: if Google Flights calendar grid had no priced cells, sample up to 3 evenly spaced dates.
        if not daily_fares:
            span_days = max(0, (win_end - win_start).days)
            offsets = sorted({0, span_days // 2, span_days}) if span_days >= 2 else [0]
            for off in offsets:
                sample_dt = win_start + timedelta(days=off)
                sample_str = sample_dt.strftime("%Y-%m-%d")
                ret_str = (sample_dt + timedelta(days=d)).strftime("%Y-%m-%d") if d else None
                if on_progress:
                    on_progress(f"[FlightFinder] Sampling {sample_str}...")
                out_c, ret_c, _ = await _scrape_cards_on_page(
                    page, origin, destination, sample_str, ret_str, passengers, cabin,
                    carry_on, checked_bags, airline, trip_type, currency,
                )
                pool = ret_c if (d and ret_c) else out_c
                prices = [_price_str_to_int(f.get("price")) for f in pool if _price_str_to_int(f.get("price")) < 999999]
                if prices:
                    daily_fares[sample_str] = min(prices)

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
        if on_progress:
            on_progress(f"[FlightFinder] Verifying lowest {dur_label} fare on {best_entry['date']}...")

        out_cards, ret_cards, verified_url = await _scrape_cards_on_page(
            page,
            origin=origin,
            destination=destination,
            date=best_entry["date"],
            return_date=best_entry["return_date"],
            passengers=passengers,
            cabin=cabin,
            carry_on=carry_on,
            checked_bags=checked_bags,
            airline=airline,
            trip_type=trip_type,
            currency=currency,
        )

        # Pick verified lowest fare from cards matching trip_type.
        pool = ret_cards if (trip_type == "round_trip" and ret_cards) else out_cards
        priced = [f for f in pool if _price_str_to_int(f.get("price")) < 999999]
        if airline and priced:
            pref = [f for f in priced if airline.lower() in f.get("airline", "").lower()]
            if pref:
                priced = pref
        best_card = min(priced, key=lambda x: _price_str_to_int(x.get("price"))) if priced else {}
        verified_int = _price_str_to_int(best_card.get("price"))
        if verified_int >= 999999:
            verified_int = best_entry["grid_price"]

        # If #1 card fare is higher than #2's grid price, verify #2 too and keep the cheaper verified option.
        if len(top_dates) > 1 and verified_int > top_dates[1]["grid_price"]:
            cand2 = top_dates[1]
            out2, ret2, url2 = await _scrape_cards_on_page(
                page, origin, destination, cand2["date"], cand2["return_date"],
                passengers, cabin, carry_on, checked_bags, airline, trip_type, currency,
            )
            pool2 = ret2 if (trip_type == "round_trip" and ret2) else out2
            priced2 = [f for f in pool2 if _price_str_to_int(f.get("price")) < 999999]
            best2 = min(priced2, key=lambda x: _price_str_to_int(x.get("price"))) if priced2 else {}
            v2_int = _price_str_to_int(best2.get("price"))
            if v2_int < verified_int:
                best_entry = cand2
                out_cards, ret_cards, verified_url = out2, ret2, url2
                best_card, verified_int = best2, v2_int

        duration_results.append({
            "trip_days": d,
            "daily_fares": daily_fares,
            "price_min": min(price_min, verified_int),
            "price_low_ceiling": max(price_low_ceil, verified_int),
            "price_median": price_median,
            "price_max": price_max,
            "top_dates": top_dates,
            "price_ranges": price_ranges,
            "preferred_window": eff_preferred,
            "verified_best": {
                "date": best_entry["date"],
                "return_date": best_entry["return_date"],
                "price": f"${verified_int}",
                "price_int": verified_int,
                "airline": best_card.get("airline") or (airline or "Available airline"),
                "stops": best_card.get("stops", 0),
                "duration": best_card.get("duration", ""),
                "separate_tickets": bool(best_card.get("separate_tickets", False)),
                "outbound": out_cards,
                "returning": ret_cards,
                "page_url": verified_url,
            },
        })

    if duration_results:
        best_dur = min(duration_results, key=lambda x: x["verified_best"]["price_int"])
        top_price_ranges = best_dur["price_ranges"]
    else:
        top_price_ranges = build_price_ranges_from_daily_fares(
            {},
            window_start,
            window_end,
            trip_days=durations[0] if durations else None,
            preferred_window=eff_preferred,
        )

    return {
        "status": "success" if duration_results else "empty",
        "origin": origin,
        "destination": destination,
        "trip_type": trip_type,
        "window_start": window_start,
        "window_end": window_end,
        "currency": currency,
        "durations": duration_results,
        "price_ranges": top_price_ranges,
        "preferred_window": eff_preferred,
    }


def scan_flexible_range_headless(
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
    preferred_window: str | None = None,
) -> dict:
    return _RUNNER.run_with_context(
        lambda page: _scan_flexible_range_on_page(
            page,
            origin=origin,
            destination=destination,
            window_start=window_start,
            window_end=window_end,
            durations=durations,
            trip_type=trip_type,
            passengers=passengers,
            cabin=cabin,
            carry_on=carry_on,
            checked_bags=checked_bags,
            airline=airline,
            currency=currency,
            on_progress=on_progress,
            preferred_window=preferred_window,
        ),
        timeout=120,
    )


def scan_flexible_range(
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
    """Dispatches flexible date-range scanning to SerpApi primary or Playwright fallback."""
    norm_origin, _ = _normalize_location(origin)
    norm_dest, _ = _normalize_location(destination)
    eff_preferred = _normalize_preferred_window(preferred_window)
    api_key = get_serpapi_key()
    settings = get_serpapi_settings()

    if api_key:
        try:
            with SerpApiFlightProvider(api_key) as provider:
                res = provider.scan_range(
                    origin=norm_origin,
                    destination=norm_dest,
                    window_start=window_start,
                    window_end=window_end,
                    durations=durations,
                    trip_type=trip_type,
                    passengers=passengers,
                    cabin=cabin,
                    carry_on=carry_on,
                    checked_bags=checked_bags,
                    airline=airline,
                    currency=currency,
                    on_progress=on_progress,
                    verify_best=verify_best,
                    is_poll=is_poll,
                    preferred_window=eff_preferred,
                )
            res["provider"] = "serpapi"
            return res
        except (FlightQuotaExceededError, FlightAuthError):
            if not settings.get("allow_playwright_fallback"):
                raise

    res = scan_flexible_range_headless(
        origin=norm_origin,
        destination=norm_dest,
        window_start=window_start,
        window_end=window_end,
        durations=durations,
        trip_type=trip_type,
        passengers=passengers,
        cabin=cabin,
        carry_on=carry_on,
        checked_bags=checked_bags,
        airline=airline,
        currency=currency,
        on_progress=on_progress,
        preferred_window=eff_preferred,
    )
    res["provider"] = "playwright"
    return res


def _save_search_cache(entry: dict) -> None:
    try:
        LAST_SEARCH_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        cache: dict = {}
        if LAST_SEARCH_CACHE_PATH.exists():
            try:
                cache = json.loads(LAST_SEARCH_CACHE_PATH.read_text(encoding="utf-8"))
            except Exception:
                cache = {}
        entry = {**entry, "timestamp": datetime.now().isoformat()}
        cache["latest"] = entry
        if entry.get("trip_type"):
            cache[entry["trip_type"]] = entry
        if entry.get("is_range"):
            cache["range"] = entry
        LAST_SEARCH_CACHE_PATH.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[FlightFinder] ⚠️ Could not save search cache: {e}")


def _load_search_cache() -> dict:
    if not LAST_SEARCH_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(LAST_SEARCH_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _open_url_in_browser(url: str) -> bool:
    if not SerpApiFlightProvider.is_safe_google_flights_url(url):
        return False
    try:
        opened = webbrowser.open(url)
        if not opened and not is_windows() and not is_mac():
            subprocess.Popen(["xdg-open", url])
        return True
    except Exception as e:
        print(f"[FlightFinder] ⚠️ Could not open browser: {e}")
        return False


def _lookup_cached_flight_entry(params: dict, date_hint: str = "") -> tuple[dict | None, str | None]:
    """Resolves a matching cached flight search entry or builds a direct Google Flights link."""
    cache = _load_search_cache()
    req_type = str(params.get("trip_type") or "").strip().lower().replace("-", "_").replace(" ", "_")
    entry = None

    if cache:
        if req_type in ("one_way", "oneway"):
            entry = cache.get("one_way")
        elif req_type in ("round_trip", "roundtrip"):
            entry = cache.get("round_trip")

        if entry is None and date_hint:
            hint_iso = _parse_date(date_hint)
            for key in ("latest", "range", "round_trip", "one_way"):
                cand = cache.get(key)
                if cand and cand.get("date") == hint_iso:
                    entry = cand
                    break

        if entry is None:
            entry = cache.get("latest")

    if (not entry or not entry.get("page_url")) and params.get("origin") and params.get("destination") and (date_hint or params.get("date")):
        orig, _ = _normalize_location(str(params.get("origin") or ""))
        dest, _ = _normalize_location(str(params.get("destination") or ""))
        dep = _parse_date(str(date_hint or params.get("date") or ""))
        ret_raw = str(params.get("return_date") or "").strip()
        ret = _parse_date(ret_raw) if ret_raw else None
        eff_type = "one_way" if (req_type in ("one_way", "oneway") or not ret) else "round_trip"
        curr = str(params.get("currency") or DEFAULT_CURRENCY).strip().upper()
        direct_url = _build_google_flights_url(orig, dest, dep, ret, trip_type=eff_type, currency=curr)
        return {
            "origin": orig,
            "destination": dest,
            "date": dep,
            "return_date": ret,
            "trip_type": eff_type,
            "currency": curr,
            "page_url": direct_url,
        }, direct_url

    return entry, None


def _open_cached_flight(params: dict, date_hint: str = "") -> str:
    entry, direct_url = _lookup_cached_flight_entry(params, date_hint=date_hint)
    if direct_url and entry:
        if _open_url_in_browser(direct_url):
            return f"Opened Google Flights for {entry['origin']} to {entry['destination']} on {entry['date']} in your browser."
        return f"I couldn't launch your browser, sir, but the flight link is: {direct_url}"

    if not entry or not entry.get("page_url"):
        return "I couldn't find a matching saved flight link, sir. Tell me the route and dates to search first."

    if not _open_url_in_browser(entry["page_url"]):
        return f"I couldn't launch your browser, sir, but the flight link is: {entry['page_url']}"

    label = "one-way" if entry.get("trip_type") == "one_way" else "round-trip"
    date_part = entry.get("date", "")
    if entry.get("return_date"):
        date_part += f" to {entry['return_date']}"
    return (
        f"Opened the {label} {entry.get('origin')} to {entry.get('destination')} option "
        f"({date_part}, {entry.get('price', '')} {entry.get('currency', DEFAULT_CURRENCY)} on {entry.get('airline', 'Google Flights')}) "
        f"in your browser."
    )


def _format_spoken(
    outbound: list[dict],
    returning: list[dict],
    origin: str,
    destination: str,
    date: str,
    return_date: str | None = None,
    carry_on: int = 0,
    checked_bags: int = 0,
    trip_type: str = "one_way",
    baggage_note: str | None = None,
) -> str:
    trip_desc = f"{origin} to {destination} on {date}" + (f" returning {return_date}" if return_date else "")
    if not outbound:
        return (
            f"I couldn't find any flights for {trip_desc}, sir. "
            f"Try adjusting the dates or destination airport."
        )

    bag_desc = _format_baggage_summary(carry_on, checked_bags, baggage_note=baggage_note)

    if trip_type == "one_way" or not return_date:
        lines = [f"Here are the top one-way flights from {origin} to {destination} on {date}{bag_desc}, sir."]
        for i, f in enumerate(outbound[:3], 1):
            airline = f.get("airline", "Unknown airline")
            departure = f.get("departure", "--:--")
            arrival = f.get("arrival", "--:--")
            duration = f.get("duration", "")
            stops = f.get("stops", 0)
            price = f.get("price", "")
            currency = f.get("currency", DEFAULT_CURRENCY)

            stop_str = "non-stop" if stops == 0 else f"{stops} stop{'s' if stops > 1 else ''}"
            price_str = f"{price} {currency}".strip() if price else "price unavailable"
            dur_str = f", {duration}" if duration else ""

            bag_note = ""
            if carry_on == 0 and checked_bags == 0:
                if f.get("carry_on") == 0:
                    bag_note = " (basic fare, no carry-on included)"
                elif f.get("carry_on") == 1:
                    bag_note = " (1 carry-on included)"

            lines.append(
                f"Option {i}: {airline}, departing {departure}, "
                f"arriving {arrival}{dur_str}, {stop_str}, {price_str}{bag_note}."
            )

        priced = [f for f in outbound if _price_str_to_int(f.get("price")) < 999999]
        if priced:
            cheapest = min(priced, key=lambda x: _price_str_to_int(x["price"]))
            lines.append(
                f"The cheapest one-way option is {cheapest.get('airline')} "
                f"at {cheapest.get('price')} {cheapest.get('currency', DEFAULT_CURRENCY)}."
            )
        return " ".join(lines)

    # Round-trip formatting (never mislabeled as one-way even if return leg cards failed to expand).
    if not returning:
        priced_rt = [f for f in outbound if _price_str_to_int(f.get("price")) < 999999]
        cheapest_rt = min(priced_rt, key=lambda x: _price_str_to_int(x["price"])) if priced_rt else outbound[0]
        rt_stops_num = cheapest_rt.get("stops", 0)
        if rt_stops_num is None:
            rt_stops_num = 0
        out_stops = "non-stop" if rt_stops_num == 0 else f"{rt_stops_num} stop{'s' if rt_stops_num > 1 else ''}"
        return (
            f"For a round trip from {origin} to {destination} departing {date} and returning {return_date}{bag_desc}, "
            f"round-trip fares start around {cheapest_rt.get('price', 'unavailable')} {cheapest_rt.get('currency', DEFAULT_CURRENCY)} "
            f"on {cheapest_rt.get('airline', 'available airlines')} ({cheapest_rt.get('duration', '')}, {out_stops})."
        )

    lines = [
        f"Here are the flight options for a round trip from {origin} to {destination}, "
        f"departing {date} and returning {return_date}{bag_desc}, sir."
    ]
    out0 = outbound[0]
    out_stops = "non-stop" if out0.get("stops", 0) == 0 else f"{out0.get('stops')} stop{'s' if out0.get('stops', 0) > 1 else ''}"
    lines.append(
        f"For your outbound flight on {date}, the recommended option is {out0.get('airline')}, "
        f"leaving {origin} at {out0.get('departure')} and arriving in {destination} at {out0.get('arrival')} "
        f"({out0.get('duration')}, {out_stops})."
    )

    cheapest_ret = min(returning, key=lambda x: _price_str_to_int(x.get("price")))
    same_airline_ret = next(
        (r for r in returning if out0.get("airline", "").lower() in r.get("airline", "").lower()),
        None,
    )
    cheap_stops = "non-stop" if cheapest_ret.get("stops", 0) == 0 else f"{cheapest_ret.get('stops')} stop{'s' if cheapest_ret.get('stops', 0) > 1 else ''}"

    if cheapest_ret.get("airline", "").lower() != out0.get("airline", "").lower() or cheapest_ret.get("separate_tickets"):
        lines.append(
            f"The lowest combined round-trip total is {cheapest_ret.get('price')} {cheapest_ret.get('currency', DEFAULT_CURRENCY)}. "
            f"Please note this lowest price requires separate tickets: flying {out0.get('airline')} outbound and "
            f"{cheapest_ret.get('airline')} on the return flight departing at {cheapest_ret.get('departure')} "
            f"({cheapest_ret.get('duration')}, {cheap_stops})."
        )
        if same_airline_ret and same_airline_ret != cheapest_ret:
            same_stops = "non-stop" if same_airline_ret.get("stops", 0) == 0 else f"{same_airline_ret.get('stops')} stop{'s' if same_airline_ret.get('stops', 0) > 1 else ''}"
            lines.append(
                f"If you prefer to fly {out0.get('airline')} both ways ({same_stops}), the total round-trip fare is "
                f"{same_airline_ret.get('price')} {same_airline_ret.get('currency', DEFAULT_CURRENCY)}, returning at "
                f"{same_airline_ret.get('departure')} and arriving at {same_airline_ret.get('arrival')}."
            )
    else:
        lines.append(
            f"The round-trip flight on {cheapest_ret.get('airline')} is {cheapest_ret.get('price')} "
            f"{cheapest_ret.get('currency', DEFAULT_CURRENCY)} total, returning at {cheapest_ret.get('departure')} ({cheap_stops})."
        )

    if len(outbound) > 1:
        alt = outbound[1]
        alt_stops = "non-stop" if alt.get("stops", 0) == 0 else f"{alt.get('stops')} stop{'s' if alt.get('stops', 0) > 1 else ''}"
        alt_dur = f", {alt.get('duration')}" if alt.get("duration") else ""
        lines.append(
            f"Alternatively, {alt.get('airline')} offers outbound departures at {alt.get('departure')}{alt_dur} "
            f"({alt_stops}) with round-trip fares starting from {alt.get('price')}."
        )

    return " ".join(lines)


def _normalize_discounts(discounts: list[dict] | None) -> list[dict]:
    """Ensures each discount item exposes both coupon_lookup_url and web_lookup_url."""
    if not discounts:
        return []
    normalized: list[dict] = []
    for d in discounts:
        if not isinstance(d, dict):
            continue
        item = dict(d)
        coupon_url = item.get("coupon_lookup_url") or item.get("web_lookup_url")
        if coupon_url:
            item["coupon_lookup_url"] = coupon_url
            if not item.get("web_lookup_url"):
                item["web_lookup_url"] = coupon_url
        normalized.append(item)
    return normalized


def _format_range_spoken(
    scan_res: dict,
    route_note: str | None = None,
    horizon_note: str | None = None,
    carry_on: int = 0,
    checked_bags: int = 0,
    baggage_note: str | None = None,
) -> str:
    origin = scan_res["origin"]
    dest = scan_res["destination"]
    w_start = scan_res["window_start"]
    w_end = scan_res["window_end"]
    curr = scan_res.get("currency", DEFAULT_CURRENCY)
    durations = scan_res.get("durations", [])
    eff_baggage_note = baggage_note or scan_res.get("baggage_note")

    if not durations:
        return f"I couldn't find priced dates from {origin} to {dest} between {w_start} and {w_end}, sir."

    notes = " ".join(n for n in (route_note, horizon_note) if n)
    prefix = f"{notes} " if notes else ""

    bag_desc = _format_baggage_summary(carry_on, checked_bags, baggage_note=eff_baggage_note)
    pref_label_map = {
        "beginning": "beginning-of-month",
        "mid": "mid-month",
        "end": "end-of-month",
    }

    parts: list[str] = []
    for entry in durations:
        d = entry["trip_days"]
        vb = entry["verified_best"]
        trip_label = "one-way" if d is None else f"{d}-day round-trip"
        band = f"${entry['price_min']} to ${entry['price_low_ceiling']} {curr}"
        if entry["price_min"] == entry["price_low_ceiling"]:
            band = f"around ${entry['price_min']} {curr}"

        date_span = f"on {vb['date']}" if not vb.get("return_date") else f"departing {vb['date']} and returning {vb['return_date']}"
        stops_num = vb.get("stops", 0)
        stops_str = "non-stop" if stops_num == 0 else f"{stops_num} stop{'s' if stops_num > 1 else ''}"
        dur_str = f", {vb['duration']}" if vb.get("duration") else ""
        sep_str = " (separate tickets)" if vb.get("separate_tickets") else ""
        airline_part = f" on {vb['airline']}" if vb.get("airline") else ""

        pref_win = entry.get("preferred_window") or scan_res.get("preferred_window")
        buckets = entry.get("price_ranges") or scan_res.get("price_ranges") or []
        if pref_win in pref_label_map:
            has_pref_deal = any(
                b.get("bucket") == pref_win and b.get("best_date") is not None
                for b in buckets
            )
            if has_pref_deal:
                deal_sentence = (
                    f"For your {pref_label_map[pref_win]} preference, the best deal is {vb['price']} {curr} "
                    f"{date_span}{airline_part} ({stops_str}{dur_str}){sep_str}."
                )
            else:
                deal_sentence = (
                    f"No fares were available for your {pref_label_map[pref_win]} preference, so the best overall deal is "
                    f"{vb['price']} {curr} {date_span}{airline_part} ({stops_str}{dur_str}){sep_str}."
                )
        else:
            deal_sentence = (
                f"The best verified deal is {vb['price']} {curr} {date_span}{airline_part} "
                f"({stops_str}{dur_str}){sep_str}."
            )

        line = (
            f"For a {trip_label} flight from {origin} to {dest} between {w_start} and {w_end}{bag_desc}, "
            f"the cheapest price range is {band} (peak days reach ${entry['price_max']} {curr}). "
            f"{deal_sentence}"
        )

        if buckets:
            bucket_bits: list[str] = []
            for b in buckets:
                lbl = b.get("label") or b.get("bucket", "")
                b_min = b.get("min_price")
                b_max = b.get("max_price")
                if b_min is None:
                    bucket_bits.append(f"{lbl}: no fares")
                elif b_max is not None and b_max != b_min:
                    bucket_bits.append(f"{lbl}: ${b_min}–${b_max}")
                else:
                    bucket_bits.append(f"{lbl}: ${b_min}")
            line += f" Breakdown: {'; '.join(bucket_bits)}."

        runners = [t for t in entry.get("top_dates", [])[1:3]]
        if runners:
            alt_bits = [
                f"{r['date']}" + (f" to {r['return_date']}" if r.get("return_date") else "") + f" (~${r['grid_price']})"
                for r in runners
            ]
            line += f" Runner-up dates: {', '.join(alt_bits)}."
        parts.append(line)

    return prefix + " ".join(parts)


def _format_text_report(
    outbound: list[dict],
    returning: list[dict],
    origin: str,
    destination: str,
    date: str,
    return_date: str | None,
    page_url: str,
    carry_on: int = 0,
    checked_bags: int = 0,
    baggage_note: str | None = None,
    discounts: list[dict] | None = None,
) -> str:
    if baggage_note:
        bag_filter_str = (
            f"{carry_on} carry-on (checked bags not filtered by provider)"
            if carry_on
            else "Carry-on filter only (checked bags not filtered by provider)"
        )
    elif carry_on or checked_bags:
        bag_filter_str = f"{carry_on} carry-on, {checked_bags} checked"
    else:
        bag_filter_str = "None (Base fare)"

    lines = [
        "ANUBIS — Flight Search Results",
        "─" * 50,
        f"Trip Type      : {'Round Trip' if return_date else 'One Way'}",
        f"Route          : {origin} → {destination}",
        f"Departure      : {date}",
    ]
    if return_date:
        lines.append(f"Return         : {return_date}")
    lines.append(f"Baggage Filter : {bag_filter_str}")
    if baggage_note:
        lines.append(f"Baggage Note   : {baggage_note}")
    lines += [
        f"Searched       : {datetime.now().strftime('%Y-%m-%d %H:%M')}",
        f"Source         : {page_url}",
        "─" * 50,
        "",
    ]

    if not outbound:
        lines.append("No flights found.")
        return "\n".join(lines)

    lines.append(f"OUTBOUND FLIGHTS ({origin} → {destination}):")
    for i, f in enumerate(outbound, 1):
        stops = f.get("stops", 0)
        stop_str = "Non-stop" if stops == 0 else f"{stops} stop(s)"
        c_bag = f"{f.get('carry_on')} carry-on" if f.get("carry_on") is not None else "N/A"
        chk_bag = f"{f.get('checked_bags')} checked" if f.get("checked_bags") is not None else "N/A"
        lines += [
            f"Flight {i}:",
            f"  Airline   : {f.get('airline',   'N/A')}",
            f"  Departure : {f.get('departure', 'N/A')}",
            f"  Arrival   : {f.get('arrival',   'N/A')}",
            f"  Duration  : {f.get('duration',  'N/A')}",
            f"  Stops     : {stop_str}",
            f"  Baggage   : {c_bag}, {chk_bag}",
            f"  Price     : {f.get('price', 'N/A')} {f.get('currency', DEFAULT_CURRENCY)}",
            "",
        ]

    if return_date and returning:
        lines.append("─" * 50)
        lines.append(f"RETURN OPTIONS ({destination} → {origin} on {return_date}):")
        for i, f in enumerate(returning, 1):
            stops = f.get("stops", 0)
            stop_str = "Non-stop" if stops == 0 else f"{stops} stop(s)"
            sep_str = " [Separate Tickets]" if f.get("separate_tickets") else ""
            c_bag = f"{f.get('carry_on')} carry-on" if f.get("carry_on") is not None else "N/A"
            chk_bag = f"{f.get('checked_bags')} checked" if f.get("checked_bags") is not None else "N/A"
            lines += [
                f"Option {i}{sep_str}:",
                f"  Airline       : {f.get('airline',   'N/A')}",
                f"  Departure     : {f.get('departure', 'N/A')}",
                f"  Arrival       : {f.get('arrival',   'N/A')}",
                f"  Duration      : {f.get('duration',  'N/A')}",
                f"  Stops         : {stop_str}",
                f"  Baggage       : {c_bag}, {chk_bag}",
                f"  Total RT Fare : {f.get('price', 'N/A')} {f.get('currency', DEFAULT_CURRENCY)}",
            ]
            if f.get("layover"):
                lines.append(f"  Layovers      : {f.get('layover')}")
            lines.append("")

    if discounts:
        lines.append("─" * 50)
        lines.append("VERIFIED AIRLINE DISCOUNTS:")
        for d in discounts:
            name = d.get("program_name") or d.get("carrier") or "Airline Program"
            summary = d.get("summary") or ""
            promo = d.get("promo_code")
            url = d.get("official_url") or ""
            promo_part = f" [Promo: {promo}]" if promo else ""
            lines.append(f"  - {name}{promo_part}: {summary}")
            if url:
                lines.append(f"    Official: {url}")
            coupon_url = d.get("coupon_lookup_url") or d.get("web_lookup_url")
            if coupon_url:
                lines.append(f"    Coupons : {coupon_url}")
        lines.append("")

    return "\n".join(lines)


def _save_to_desktop(content: str, origin: str, destination: str) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"flights_{origin}_{destination}_{ts}.txt".replace(" ", "_")
    desktop = Path.home() / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    filepath = desktop / filename
    filepath.write_text(content, encoding="utf-8")
    print(f"[FlightFinder] 💾 Saved: {filepath}")

    try:
        if is_windows():
            subprocess.Popen(["notepad.exe", str(filepath)])
        elif is_mac():
            subprocess.Popen(["open", "-t", str(filepath)])
        else:
            subprocess.Popen(["xdg-open", str(filepath)])
    except Exception as e:
        print(f"[FlightFinder] ⚠️ Could not open text editor: {e}")

    return str(filepath)


def _parse_common_flight_options(params: dict) -> dict:
    """Normalizes passenger, cabin, currency, airline, and baggage parameters."""
    passengers = _safe_nonneg_int(params.get("passengers"), default=1, minimum=1)
    cabin = str(params.get("cabin") or "economy").strip().lower()
    cabin = {
        "premium economy": "premium",
        "premium_economy": "premium",
        "business class": "business",
        "business_class": "business",
        "first class": "first",
        "first_class": "first",
    }.get(cabin, cabin)
    if cabin not in _CABIN_CODE:
        cabin = "economy"
    currency = str(params.get("currency") or DEFAULT_CURRENCY).strip().upper()
    if currency not in ("USD", "CAD", "EUR", "GBP", "INR"):
        currency = DEFAULT_CURRENCY
    save = _safe_bool(params.get("save"), default=False)

    carry_raw = params.get("carry_on") if params.get("carry_on") not in (None, "") else params.get("carryon")
    carry_on = _safe_nonneg_int(carry_raw, default=0, minimum=0)
    checked_raw = next(
        (params.get(k) for k in ("checked_bags", "checked_bag", "checked") if params.get(k) not in (None, "")),
        None,
    )
    checked_bags = _safe_nonneg_int(checked_raw, default=0, minimum=0)
    preferred_airline = str(params.get("airline") or "").strip().lower()
    bags_raw = str(params.get("bags") or "").lower()
    if "both" in bags_raw:
        carry_on = max(carry_on, 1)
        checked_bags = max(checked_bags, 1)
    elif "carry" in bags_raw:
        carry_on = max(carry_on, 1)
    elif "check" in bags_raw:
        checked_bags = max(checked_bags, 1)

    student: bool | None = None
    if "student" in params and params.get("student") is not None:
        raw_student = params.get("student")
        if isinstance(raw_student, str):
            low_s = raw_student.strip().lower()
            if low_s in ("true", "1", "yes", "on"):
                student = True
            elif low_s in ("false", "0", "no", "off"):
                student = False
        else:
            student = bool(raw_student)

    return {
        "passengers": passengers,
        "cabin": cabin,
        "currency": currency,
        "save": save,
        "carry_on": carry_on,
        "checked_bags": checked_bags,
        "preferred_airline": preferred_airline,
        "student": student,
    }


def flight_finder_structured(
    parameters: dict,
    on_progress: Callable[[str], None] | None = None,
    allow_open_browser: bool = False,
) -> dict:
    """Runs exact or flexible flight discovery and returns normalized structured JSON."""
    params = parameters or {}

    def _emit_progress(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    resolved = _resolve_search_window(params)
    if resolved["kind"] == "open_browser":
        entry, direct_url = _lookup_cached_flight_entry(params, date_hint=resolved.get("date_hint", ""))
        if not entry or not entry.get("page_url"):
            return {
                "status": "error",
                "mode": "cached",
                "provider": None,
                "summary": "No saved flight search is available yet. Search a route first.",
                "route": {},
                "search_params": {},
                "price_band": None,
                "best_option": None,
                "top_dates": [],
                "top_options": [],
                "discounts": [],
                "page_url": "",
            }
        if allow_open_browser:
            _open_url_in_browser(entry["page_url"])
        label = "one-way" if entry.get("trip_type") == "one_way" else "round-trip"
        date_part = entry.get("date", "") + (f" to {entry['return_date']}" if entry.get("return_date") else "")
        price_str = str(entry.get("price") or "")
        curr = entry.get("currency", DEFAULT_CURRENCY)
        airline = entry.get("airline") or "Google Flights"
        cached_discounts = _normalize_discounts(
            entry.get("discounts")
            if entry.get("discounts") is not None
            else match_flight_discounts([entry.get("airline", "")], get_travel_prefs())
        )
        if direct_url:
            summary = f"Prepared Google Flights link for {entry['origin']} → {entry['destination']} ({date_part})."
        else:
            summary = (
                f"Last saved {label} search: {entry.get('origin')} → {entry.get('destination')} "
                f"({date_part}) — {price_str} {curr} on {airline}."
            )
        return {
            "status": "cached",
            "mode": "cached",
            "provider": entry.get("provider"),
            "summary": summary,
            "route": {
                "origin": entry.get("origin", ""),
                "destination": entry.get("destination", ""),
                "raw_origin": entry.get("origin", ""),
                "raw_destination": entry.get("destination", ""),
                "route_note": None,
                "horizon_note": None,
                "baggage_note": entry.get("baggage_note"),
            },
            "search_params": {
                "origin": entry.get("origin", ""),
                "destination": entry.get("destination", ""),
                "date": entry.get("date", ""),
                "return_date": entry.get("return_date"),
                "trip_type": entry.get("trip_type", "round_trip"),
                "currency": curr,
                "preferred_window": entry.get("preferred_window"),
            },
            "price_band": None,
            "best_option": {
                "date": entry.get("date", ""),
                "return_date": entry.get("return_date"),
                "price": price_str,
                "price_int": _price_str_to_int(price_str),
                "airline": airline,
                "stops": entry.get("stops"),
                "duration": entry.get("duration") or "",
                "separate_tickets": False,
                "page_url": entry["page_url"],
            },
            "preferred_window": entry.get("preferred_window"),
            "price_ranges": entry.get("price_ranges") or [],
            "top_dates": [],
            "top_options": [],
            "discounts": cached_discounts,
            "page_url": entry["page_url"],
        }

    if resolved["kind"] in ("clarification_needed", "error"):
        return {
            "status": resolved["kind"],
            "mode": "exact",
            "provider": None,
            "summary": resolved["message"],
            "route": {},
            "search_params": dict(params),
            "price_band": None,
            "best_option": None,
            "top_dates": [],
            "top_options": [],
            "discounts": [],
            "page_url": "",
        }

    want_open_browser = (
        _safe_bool(params.get("open_browser"), False)
        or str(params.get("mode") or "").strip().lower() == "open_browser"
        or str(params.get("action") or "").strip().lower() == "open_browser"
    )

    raw_origin = str(params.get("origin") or "").strip()
    raw_dest = str(params.get("destination") or "").strip()
    if not raw_origin or not raw_dest:
        return {
            "status": "error",
            "mode": "exact",
            "provider": None,
            "summary": "Please provide both origin and destination.",
            "route": {},
            "search_params": dict(params),
            "price_band": None,
            "best_option": None,
            "top_dates": [],
            "top_options": [],
            "discounts": [],
            "page_url": "",
        }

    origin, orig_note = _normalize_location(raw_origin)
    destination, dest_note = _normalize_location(raw_dest)
    if origin.upper() == destination.upper():
        return {
            "status": "error",
            "mode": "range" if resolved["kind"] == "range" else "exact",
            "provider": None,
            "summary": "Origin and destination cannot be the same airport.",
            "route": {
                "origin": origin,
                "destination": destination,
                "raw_origin": raw_origin,
                "raw_destination": raw_dest,
            },
            "search_params": dict(params),
            "price_band": None,
            "best_option": None,
            "top_dates": [],
            "top_options": [],
            "discounts": [],
            "page_url": "",
        }
    notes_list = [n for n in (orig_note, dest_note) if n]
    route_note = f"Using primary gateway ({', '.join(notes_list)})." if notes_list else None

    opts = _parse_common_flight_options(params)
    passengers = opts["passengers"]
    cabin = opts["cabin"]
    currency = opts["currency"]
    carry_on = opts["carry_on"]
    checked_bags = opts["checked_bags"]
    preferred_airline = opts["preferred_airline"]
    discount_profile, effective_student = _resolve_discount_profile(opts["student"])
    bag_log = f" | bags: {carry_on} carry-on, {checked_bags} checked" if (carry_on or checked_bags) else ""

    route_info = {
        "origin": origin,
        "destination": destination,
        "raw_origin": raw_origin,
        "raw_destination": raw_dest,
        "route_note": route_note,
        "horizon_note": resolved.get("horizon_note"),
        "baggage_note": None,
    }

    try:
        if resolved["kind"] == "range":
            pref_window = resolved.get("preferred_window")
            _emit_progress(
                f"Scanning {origin} → {destination} ({resolved['window_start']} to {resolved['window_end']}){bag_log}..."
            )
            scan_res = scan_flexible_range(
                origin=origin,
                destination=destination,
                window_start=resolved["window_start"],
                window_end=resolved["window_end"],
                durations=resolved["durations"],
                trip_type=resolved["trip_type"],
                passengers=passengers,
                cabin=cabin,
                carry_on=carry_on,
                checked_bags=checked_bags,
                airline=preferred_airline or None,
                currency=currency,
                on_progress=_emit_progress,
                verify_best=True,
                is_poll=False,
                preferred_window=pref_window,
            )
            provider_name = scan_res.get("provider") or ("serpapi" if get_serpapi_key() else "playwright")
            baggage_note = scan_res.get("baggage_note")
            route_info = {**route_info, "baggage_note": baggage_note}

            spoken = _format_range_spoken(
                scan_res,
                route_note=route_note,
                horizon_note=resolved.get("horizon_note"),
                carry_on=carry_on,
                checked_bags=checked_bags,
                baggage_note=baggage_note,
            )
            if baggage_note:
                spoken = f"{spoken} {baggage_note}"

            durations_list = scan_res.get("durations", [])
            eff_pref_window = scan_res.get("preferred_window", pref_window)
            search_params = {
                "origin": origin,
                "destination": destination,
                "mode": "range",
                "trip_type": resolved["trip_type"],
                "window_start": resolved["window_start"],
                "window_end": resolved["window_end"],
                "search_month": str(params.get("search_month") or ""),
                "end_month": str(params.get("end_month") or ""),
                "date": resolved["window_start"],
                "date_end": resolved["window_end"],
                "trip_days": resolved["durations"][0] if resolved["durations"] else None,
                "preferred_window": eff_pref_window,
                "passengers": passengers,
                "cabin": cabin,
                "carry_on": carry_on,
                "checked_bags": checked_bags,
                "airline": preferred_airline or None,
                "currency": currency,
                "student": effective_student,
            }
            if not durations_list:
                return {
                    "status": "error",
                    "mode": "range",
                    "provider": provider_name,
                    "summary": spoken,
                    "route": route_info,
                    "search_params": search_params,
                    "price_band": None,
                    "best_option": None,
                    "preferred_window": eff_pref_window,
                    "price_ranges": scan_res.get("price_ranges") or [],
                    "top_dates": [],
                    "top_options": [],
                    "discounts": [],
                    "page_url": "",
                }

            best_dur = min(durations_list, key=lambda x: x["verified_best"]["price_int"])
            vb = best_dur["verified_best"]
            dur_price_ranges = best_dur.get("price_ranges") or scan_res.get("price_ranges") or []
            pool = vb.get("returning") if (resolved["trip_type"] == "round_trip" and vb.get("returning")) else vb.get("outbound", [])
            airlines_seen = [vb.get("airline", "")] + [f.get("airline", "") for f in (pool or [])]
            discounts = _normalize_discounts(match_flight_discounts(airlines_seen, discount_profile))

            _save_search_cache({
                "origin": origin,
                "destination": destination,
                "date": vb["date"],
                "return_date": vb.get("return_date"),
                "trip_type": resolved["trip_type"],
                "is_range": True,
                "price": vb["price"],
                "currency": currency,
                "airline": vb["airline"],
                "stops": vb.get("stops"),
                "duration": vb.get("duration", ""),
                "page_url": vb.get("page_url", ""),
                "provider": provider_name,
                "baggage_note": baggage_note,
                "preferred_window": eff_pref_window,
                "price_ranges": dur_price_ranges,
                "discounts": discounts,
            })
            if allow_open_browser and want_open_browser and vb.get("page_url"):
                _open_url_in_browser(vb["page_url"])

            return {
                "status": "ok",
                "mode": "range",
                "provider": provider_name,
                "summary": spoken,
                "route": route_info,
                "search_params": search_params,
                "price_band": {
                    "min": best_dur["price_min"],
                    "low_ceiling": best_dur["price_low_ceiling"],
                    "median": best_dur["price_median"],
                    "max": best_dur["price_max"],
                    "currency": currency,
                },
                "best_option": {
                    "date": vb["date"],
                    "return_date": vb.get("return_date"),
                    "price": vb["price"],
                    "price_int": vb["price_int"],
                    "airline": vb["airline"],
                    "stops": vb.get("stops", 0),
                    "duration": vb.get("duration", ""),
                    "separate_tickets": bool(vb.get("separate_tickets", False)),
                    "page_url": vb.get("page_url", ""),
                },
                "preferred_window": eff_pref_window,
                "price_ranges": dur_price_ranges,
                "top_dates": best_dur.get("top_dates", [])[:3],
                "top_options": (pool or [])[:5],
                "discounts": discounts,
                "page_url": vb.get("page_url", ""),
            }

        # Exact date search
        date = resolved["date"]
        return_date = resolved["return_date"]
        trip_type = resolved["trip_type"]

        _emit_progress(
            f"Checking {origin} → {destination} ({date}{' to ' + return_date if return_date else ', one-way'}){bag_log}..."
        )
        _LAST_PROVIDER_LOCAL.provider = None
        outbound, returning, page_url, baggage_note = search_flights(
            origin=origin,
            destination=destination,
            date=date,
            return_date=return_date,
            passengers=passengers,
            cabin=cabin,
            carry_on=carry_on,
            checked_bags=checked_bags,
            airline=preferred_airline or None,
            trip_type=trip_type,
            currency=currency,
            fetch_return_legs=True,
            is_poll=False,
        )
        provider_name = getattr(_LAST_PROVIDER_LOCAL, "provider", None) or (
            "serpapi" if get_serpapi_key() else "playwright"
        )
        route_info = {**route_info, "baggage_note": baggage_note}

        search_params = {
            "origin": origin,
            "destination": destination,
            "mode": "exact",
            "trip_type": trip_type,
            "date": date,
            "return_date": return_date,
            "passengers": passengers,
            "cabin": cabin,
            "carry_on": carry_on,
            "checked_bags": checked_bags,
            "airline": preferred_airline or None,
            "currency": currency,
            "student": effective_student,
        }
        if not outbound:
            return {
                "status": "error",
                "mode": "exact",
                "provider": provider_name,
                "summary": (
                    f"I couldn't find any flights for {origin} to {destination} on {date}"
                    + (f" returning {return_date}" if return_date else "")
                    + "."
                ),
                "route": route_info,
                "search_params": search_params,
                "price_band": None,
                "best_option": None,
                "top_dates": [],
                "top_options": [],
                "discounts": [],
                "page_url": page_url or "",
            }

        pool = returning if (trip_type == "round_trip" and returning) else outbound
        priced = [f for f in pool if _price_str_to_int(f.get("price")) < 999999]
        if preferred_airline and priced:
            pref = [f for f in priced if preferred_airline in f.get("airline", "").lower()]
            if pref:
                priced = pref
        best_card = min(priced, key=lambda x: _price_str_to_int(x.get("price"))) if priced else outbound[0]

        airlines_seen = [f.get("airline", "") for f in (pool or outbound)]
        discounts = _normalize_discounts(match_flight_discounts(airlines_seen, discount_profile))

        _save_search_cache({
            "origin": origin,
            "destination": destination,
            "date": date,
            "return_date": return_date,
            "trip_type": trip_type,
            "is_range": False,
            "price": best_card.get("price", ""),
            "currency": best_card.get("currency", currency),
            "airline": best_card.get("airline", ""),
            "stops": best_card.get("stops"),
            "duration": best_card.get("duration", ""),
            "page_url": page_url,
            "provider": provider_name,
            "baggage_note": baggage_note,
            "discounts": discounts,
        })
        if allow_open_browser and want_open_browser and page_url:
            _open_url_in_browser(page_url)

        spoken = _format_spoken(
            outbound,
            returning,
            origin,
            destination,
            date,
            return_date,
            carry_on,
            checked_bags,
            trip_type=trip_type,
            baggage_note=baggage_note,
        )
        if route_note:
            spoken = f"{route_note} {spoken}"
        if baggage_note:
            spoken = f"{spoken} {baggage_note}"

        best_price_str = best_card.get("price", "")
        return {
            "status": "ok",
            "mode": "exact",
            "provider": provider_name,
            "summary": spoken,
            "route": route_info,
            "search_params": search_params,
            "price_band": None,
            "best_option": {
                "date": date,
                "return_date": return_date,
                "price": best_price_str,
                "price_int": _price_str_to_int(best_price_str),
                "airline": best_card.get("airline", ""),
                "stops": best_card.get("stops", 0),
                "duration": best_card.get("duration", ""),
                "separate_tickets": bool(best_card.get("separate_tickets", False)),
                "page_url": page_url,
            },
            "top_dates": [],
            "top_options": (pool or outbound)[:5],
            "discounts": discounts,
            "page_url": page_url,
        }
    except Exception as e:
        err_msg = _format_exception(e)
        print(f"[FlightFinder] ❌ {err_msg}")
        return {
            "status": "error",
            "mode": "range" if resolved["kind"] == "range" else "exact",
            "provider": None,
            "summary": f"Flight search failed: {err_msg}",
            "route": route_info,
            "search_params": dict(params),
            "price_band": None,
            "best_option": None,
            "top_dates": [],
            "top_options": [],
            "discounts": [],
            "page_url": "",
        }


def flight_finder(
    parameters: dict,
    player=None,
    speak=None,
    on_progress: Callable[[str], None] | None = None,
) -> str:
    params = parameters or {}

    def _emit_progress(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass
        elif player:
            try:
                player.write_log(msg)
            except Exception:
                pass

    resolved = _resolve_search_window(params)
    if resolved["kind"] == "open_browser":
        return _open_cached_flight(params, date_hint=resolved.get("date_hint", ""))
    if resolved["kind"] == "clarification_needed":
        return resolved["message"]
    if resolved["kind"] == "error":
        return resolved["message"]

    want_open_browser = (
        _safe_bool(params.get("open_browser"), False)
        or str(params.get("mode") or "").strip().lower() == "open_browser"
        or str(params.get("action") or "").strip().lower() == "open_browser"
    )

    raw_origin = str(params.get("origin") or "").strip()
    raw_dest = str(params.get("destination") or "").strip()
    if not raw_origin or not raw_dest:
        return "Please provide both origin and destination, sir."

    origin, orig_note = _normalize_location(raw_origin)
    destination, dest_note = _normalize_location(raw_dest)
    if origin.upper() == destination.upper():
        return "Origin and destination cannot be the same airport, sir."
    route_note = None
    if orig_note or dest_note:
        parts = [n for n in (orig_note, dest_note) if n]
        route_note = f"Using primary gateway ({', '.join(parts)})."

    opts = _parse_common_flight_options(params)
    passengers = opts["passengers"]
    cabin = opts["cabin"]
    currency = opts["currency"]
    save = opts["save"]
    carry_on = opts["carry_on"]
    checked_bags = opts["checked_bags"]
    preferred_airline = opts["preferred_airline"]
    discount_profile, _ = _resolve_discount_profile(opts["student"])

    bag_log = f" | bags: {carry_on} carry-on, {checked_bags} checked" if (carry_on or checked_bags) else ""

    try:
        if resolved["kind"] == "range":
            pref_window = resolved.get("preferred_window")
            _emit_progress(
                f"[FlightFinder] Scanning {origin} → {destination} "
                f"({resolved['window_start']} to {resolved['window_end']}){bag_log}"
            )
            scan_res = scan_flexible_range(
                origin=origin,
                destination=destination,
                window_start=resolved["window_start"],
                window_end=resolved["window_end"],
                durations=resolved["durations"],
                trip_type=resolved["trip_type"],
                passengers=passengers,
                cabin=cabin,
                carry_on=carry_on,
                checked_bags=checked_bags,
                airline=preferred_airline or None,
                currency=currency,
                on_progress=_emit_progress,
                verify_best=True,
                is_poll=False,
                preferred_window=pref_window,
            )
            provider_name = scan_res.get("provider") or ("serpapi" if get_serpapi_key() else "playwright")
            baggage_note = scan_res.get("baggage_note")
            discounts: list[dict] = []

            if scan_res["durations"]:
                best_dur = min(scan_res["durations"], key=lambda x: x["verified_best"]["price_int"])
                best0 = best_dur["verified_best"]
                dur_price_ranges = best_dur.get("price_ranges") or scan_res.get("price_ranges") or []
                eff_pref_window = scan_res.get("preferred_window", pref_window)
                pool = best0.get("returning") if (resolved["trip_type"] == "round_trip" and best0.get("returning")) else best0.get("outbound", [])
                airlines_seen = [best0.get("airline", "")] + [f.get("airline", "") for f in (pool or [])]
                discounts = _normalize_discounts(match_flight_discounts(airlines_seen, discount_profile))

                _save_search_cache({
                    "origin": origin,
                    "destination": destination,
                    "date": best0["date"],
                    "return_date": best0.get("return_date"),
                    "trip_type": resolved["trip_type"],
                    "is_range": True,
                    "price": best0["price"],
                    "currency": currency,
                    "airline": best0["airline"],
                    "stops": best0.get("stops"),
                    "duration": best0.get("duration", ""),
                    "page_url": best0["page_url"],
                    "provider": provider_name,
                    "baggage_note": baggage_note,
                    "preferred_window": eff_pref_window,
                    "price_ranges": dur_price_ranges,
                    "discounts": discounts,
                })
                if want_open_browser and best0.get("page_url"):
                    _open_url_in_browser(best0["page_url"])

            spoken = _format_range_spoken(
                scan_res,
                route_note=route_note,
                horizon_note=resolved.get("horizon_note"),
                carry_on=carry_on,
                checked_bags=checked_bags,
                baggage_note=baggage_note,
            )
            if baggage_note:
                spoken = f"{spoken} {baggage_note}"
            relevant_discounts = [d for d in discounts if d.get("eligible_highlight")]
            if relevant_discounts:
                spoken = f"{spoken} {format_discounts_spoken(relevant_discounts)}"
            if speak:
                speak(spoken)
            return spoken

        # Exact date search
        date = resolved["date"]
        return_date = resolved["return_date"]
        trip_type = resolved["trip_type"]

        _emit_progress(
            f"[FlightFinder] {origin} → {destination} "
            f"({date}{' to ' + return_date if return_date else ', one-way'}){bag_log}"
        )
        if speak:
            speak_msg = (
                f"Searching round-trip flights from {origin} to {destination}, departing {date} and returning {return_date}, sir."
                if return_date
                else f"Searching one-way flights from {origin} to {destination} on {date}, sir."
            )
            speak(speak_msg)

        _LAST_PROVIDER_LOCAL.provider = None
        outbound, returning, page_url, baggage_note = search_flights(
            origin=origin,
            destination=destination,
            date=date,
            return_date=return_date,
            passengers=passengers,
            cabin=cabin,
            carry_on=carry_on,
            checked_bags=checked_bags,
            airline=preferred_airline or None,
            trip_type=trip_type,
            currency=currency,
            fetch_return_legs=True,
            is_poll=False,
        )
        provider_name = getattr(_LAST_PROVIDER_LOCAL, "provider", None) or (
            "serpapi" if get_serpapi_key() else "playwright"
        )

        if not outbound:
            return (
                f"I couldn't find any flights for {origin} to {destination} on {date}"
                + (f" returning {return_date}" if return_date else "")
                + ", sir."
            )

        pool = returning if (trip_type == "round_trip" and returning) else outbound
        priced = [f for f in pool if _price_str_to_int(f.get("price")) < 999999]
        best_card = min(priced, key=lambda x: _price_str_to_int(x["price"])) if priced else outbound[0]

        airlines_seen = [f.get("airline", "") for f in (pool or outbound)]
        discounts = _normalize_discounts(match_flight_discounts(airlines_seen, discount_profile))

        _save_search_cache({
            "origin": origin,
            "destination": destination,
            "date": date,
            "return_date": return_date,
            "trip_type": trip_type,
            "is_range": False,
            "price": best_card.get("price", ""),
            "currency": best_card.get("currency", currency),
            "airline": best_card.get("airline", ""),
            "stops": best_card.get("stops"),
            "duration": best_card.get("duration", ""),
            "page_url": page_url,
            "provider": provider_name,
            "baggage_note": baggage_note,
            "discounts": discounts,
        })
        if want_open_browser and page_url:
            _open_url_in_browser(page_url)

        spoken = _format_spoken(
            outbound,
            returning,
            origin,
            destination,
            date,
            return_date,
            carry_on,
            checked_bags,
            trip_type=trip_type,
            baggage_note=baggage_note,
        )
        if route_note:
            spoken = f"{route_note} {spoken}"
        if baggage_note:
            spoken = f"{spoken} {baggage_note}"
        relevant_discounts = [d for d in discounts if d.get("eligible_highlight")]
        if relevant_discounts:
            spoken = f"{spoken} {format_discounts_spoken(relevant_discounts)}"
        if speak:
            speak(spoken)

        result = spoken
        if save and outbound:
            report = _format_text_report(
                outbound,
                returning,
                origin,
                destination,
                date,
                return_date,
                page_url,
                carry_on,
                checked_bags,
                baggage_note=baggage_note,
                discounts=discounts,
            )
            saved_path = _save_to_desktop(report, origin, destination)
            result += f" Results saved to Desktop: {saved_path}"

        return result

    except Exception as e:
        err_msg = _format_exception(e)
        print(f"[FlightFinder] ❌ {err_msg}")
        return f"Flight search failed, sir: {err_msg}"
