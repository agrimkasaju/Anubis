# actions/flight_tracker.py

"""
Autonomous flight price tracking and polling engine for Anubis.
Monitors flight fares across exact dates or flexible month/date windows with exact
baggage allowance filters, running quiet headless checks during evening hours
(5:00 PM & 8:30 PM) and alerting on price drops.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import math
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

# Ensure project root in sys.path
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from actions.flight_discounts import format_discounts_spoken, match_flight_discounts
from actions.flight_finder import (
    _LAST_PROVIDER_LOCAL,
    _build_google_flights_url,
    _check_booking_horizon,
    _format_baggage_summary,
    _normalize_location,
    _parse_date,
    _parse_trip_days,
    _resolve_search_window,
    scan_flexible_range,
    search_flights,
)
from actions.flight_providers import FlightQuotaExceededError, write_json_atomic
from config import get_travel_prefs
from memory.config_manager import get_serpapi_key

TRACKERS_FILE = project_root / "data" / "flight_trackers.json"
TRACKERS_LOCK_FILE = project_root / "data" / ".flight_trackers.lock"

_PLACEHOLDER_AIRLINES: frozenset[str] = frozenset({
    "",
    "available airline",
    "available airlines",
    "unknown",
    "unknown airline",
    "google flights",
    "n/a",
    "na",
    "none",
})


def _normalize_preferred_window_safe(raw: Optional[str]) -> Optional[str]:
    """Normalizes preferred window bucket names using flight_providers/flight_finder if present, else locally."""
    if raw is None:
        return None
    for mod_name in ("actions.flight_providers", "actions.flight_finder"):
        try:
            mod = __import__(mod_name, fromlist=["_normalize_preferred_window"])
            fn = getattr(mod, "_normalize_preferred_window", None)
            if callable(fn):
                return fn(raw)
        except Exception:
            pass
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


def _extract_preferred_window_safe(*texts: Optional[str]) -> Optional[str]:
    """Extracts 'beginning'|'mid'|'end' from free-text window phrases."""
    for text in texts:
        if not text or not isinstance(text, str):
            continue
        for mod_name in ("actions.flight_providers", "actions.flight_finder"):
            try:
                mod = __import__(mod_name, fromlist=["_extract_preferred_window"])
                fn = getattr(mod, "_extract_preferred_window", None)
                if callable(fn):
                    res = fn(text)
                    if res:
                        return res
            except Exception:
                pass
        low = text.lower()
        if re.search(r"\b(?:beginning|early|start\s+of|first\s+week)\b", low):
            return "beginning"
        if re.search(r"\b(?:mid(?:dle)?(?:\s+of)?(?:\s+|-|$)|mid[- ]?month)\b", low):
            return "mid"
        if re.search(r"\b(?:end\s+of|near\s+(?:the\s+)?end|late\s+(?:in|this|next)|last\s+week)\b", low):
            return "end"
    return None


def _compute_price_ranges_safe(
    daily_fares: dict[str, int],
    window_start: str,
    window_end: str,
    trip_days: Optional[int] = None,
    preferred_window: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Computes 3-bucket price ranges via flight_providers if available, else local 3-way slicing."""
    eff_pref = _normalize_preferred_window_safe(preferred_window)
    try:
        from actions import flight_providers as _fp
        fn = getattr(_fp, "build_price_ranges_from_daily_fares", None)
        if callable(fn):
            return fn(
                daily_fares or {},
                window_start,
                window_end,
                trip_days=trip_days,
                preferred_window=eff_pref,
            )
    except Exception:
        pass

    try:
        ws = datetime.strptime(window_start, "%Y-%m-%d")
        we = datetime.strptime(window_end, "%Y-%m-%d")
    except Exception:
        return []
    if we < ws:
        return []

    total_days = (we - ws).days + 1
    if total_days >= 3:
        split1 = total_days // 3
        split2 = (2 * total_days) // 3
        ranges_bounds = [
            ("beginning", "Beginning", ws, ws + timedelta(days=split1 - 1)),
            ("mid", "Mid", ws + timedelta(days=split1), ws + timedelta(days=split2 - 1)),
            ("end", "End", ws + timedelta(days=split2), we),
        ]
    elif total_days == 2:
        ranges_bounds = [
            ("beginning", "Beginning", ws, ws),
            ("mid", "Mid", ws, we),
            ("end", "End", we, we),
        ]
    else:
        ranges_bounds = [
            ("beginning", "Beginning", ws, we),
            ("mid", "Mid", ws, we),
            ("end", "End", ws, we),
        ]

    fares = daily_fares if isinstance(daily_fares, dict) else {}
    buckets: list[dict[str, Any]] = []
    for key, label, b_start, b_end in ranges_bounds:
        s_iso = b_start.strftime("%Y-%m-%d")
        e_iso = b_end.strftime("%Y-%m-%d")
        in_bucket = sorted(
            (iso, int(p))
            for iso, p in fares.items()
            if isinstance(iso, str)
            and s_iso <= iso <= e_iso
            and isinstance(p, (int, float))
            and not isinstance(p, bool)
            and int(p) > 0
        )
        if in_bucket:
            prices = [p for _, p in in_bucket]
            best_iso, _ = min(in_bucket, key=lambda kv: (kv[1], kv[0]))
            best_ret: Optional[str] = None
            if trip_days:
                best_ret = (datetime.strptime(best_iso, "%Y-%m-%d") + timedelta(days=int(trip_days))).strftime("%Y-%m-%d")
            min_p: Optional[int] = min(prices)
            max_p: Optional[int] = max(prices)
        else:
            best_iso = None
            best_ret = None
            min_p = None
            max_p = None

        buckets.append({
            "bucket": key,
            "label": label,
            "start_date": s_iso,
            "end_date": e_iso,
            "min_price": min_p,
            "max_price": max_p,
            "best_date": best_iso,
            "best_return_date": best_ret,
            "selected": bool(eff_pref and key == eff_pref),
        })
    return buckets


def _format_price_ranges_summary(
    price_ranges: list[dict],
    currency: str = "CAD",
    preferred_window: Optional[str] = None,
) -> str:
    """Formats a concise 3-bucket summary, e.g. 'Beginning ($1940–$2010), Mid* ($1890–$1985), End (N/A) CAD'."""
    if not isinstance(price_ranges, list) or not price_ranges:
        return ""
    eff_pref = _normalize_preferred_window_safe(preferred_window)
    curr = (currency or "CAD").strip().upper()
    parts: list[str] = []
    has_price = False

    for b in price_ranges:
        if not isinstance(b, dict):
            continue
        key = str(b.get("bucket") or "").strip().lower()
        label = str(b.get("label") or key.capitalize() or "Range").strip()
        is_sel = bool(b.get("selected")) or (bool(eff_pref) and key == eff_pref)
        star = "*" if is_sel else ""
        min_p = b.get("min_price")
        max_p = b.get("max_price")
        if isinstance(min_p, (int, float)) and not isinstance(min_p, bool) and int(min_p) > 0:
            has_price = True
            min_i = int(round(min_p))
            if isinstance(max_p, (int, float)) and not isinstance(max_p, bool) and int(max_p) > 0:
                max_i = int(round(max_p))
                price_txt = f"(${min_i})" if min_i == max_i else f"(${min_i}–${max_i})"
            else:
                price_txt = f"(${min_i})"
        else:
            price_txt = "(N/A)"
        parts.append(f"{label}{star} {price_txt}")

    if not parts:
        return ""
    summary = ", ".join(parts)
    return f"{summary} {curr}" if (has_price and curr) else summary


def _scan_flexible_range_compat(**kwargs: Any) -> dict:
    """Calls scan_flexible_range, forwarding preferred_window only when supported by the target signature."""
    try:
        sig = inspect.signature(scan_flexible_range)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not has_varkw and "preferred_window" not in sig.parameters:
            kwargs.pop("preferred_window", None)
    except (TypeError, ValueError):
        pass
    return scan_flexible_range(**kwargs)


def _match_tracker_discounts(*carrier_sources: Any) -> list[dict[str, Any]]:
    """Collects non-placeholder carrier names and matches airline discounts/coupons."""
    carriers: list[str] = []
    seen: set[str] = set()
    for src in carrier_sources:
        items = src if isinstance(src, (list, tuple)) else [src]
        for raw in items:
            if not isinstance(raw, str):
                continue
            cleaned = raw.strip()
            low = cleaned.lower()
            if not cleaned or low in _PLACEHOLDER_AIRLINES:
                continue
            if low not in seen:
                seen.add(low)
                carriers.append(cleaned)
    if not carriers:
        return []
    return match_flight_discounts(carriers, profile=get_travel_prefs())


@contextlib.contextmanager
def _trackers_file_lock(exclusive: bool = True):
    """Advisory file lock serializing reads/writes between FlightPollerDaemon and dashboard API."""
    TRACKERS_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    with open(TRACKERS_LOCK_FILE, "a+", encoding="utf-8") as lock_fh:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(lock_fh.fileno(), mode)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _ensure_data_dir():
    TRACKERS_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not TRACKERS_FILE.exists():
        TRACKERS_FILE.write_text(json.dumps({"trackers": []}, indent=2), encoding="utf-8")


def _load_data() -> dict:
    with _trackers_file_lock(exclusive=False):
        _ensure_data_dir()
        try:
            return json.loads(TRACKERS_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[FlightTracker] ⚠️ Error loading tracker data: {e}")
            return {"trackers": []}


def _save_data(data: dict):
    write_json_atomic(TRACKERS_FILE, data, lock_path=TRACKERS_LOCK_FILE)


def _price_to_int(price_val: str | int | float | None) -> int:
    if isinstance(price_val, bool) or price_val is None:
        return 999999
    if isinstance(price_val, (int, float)):
        if math.isfinite(price_val) and price_val > 0:
            return int(round(price_val))
        return 999999
    m = re.search(r"[\d,]+(?:\.\d+)?", str(price_val or ""))
    if not m:
        return 999999
    try:
        val = int(round(float(m.group(0).replace(",", ""))))
    except (ValueError, TypeError):
        return 999999
    return val if val > 0 else 999999


def _send_desktop_notification(title: str, message: str):
    """Dispatches a native Linux notification with audio chime."""
    try:
        subprocess.Popen(["paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"])
    except Exception:
        pass
    try:
        subprocess.Popen([
            "gdbus", "call", "--session",
            "--dest", "org.freedesktop.Notifications",
            "--object-path", "/org/freedesktop/Notifications",
            "--method", "org.freedesktop.Notifications.Notify",
            "Anubis", "0", "airplane", title, message, "[]", "{}", "10000",
        ])
    except Exception as e:
        print(f"[FlightTracker] ⚠️ Notification failed: {e}")


def _resolve_calendar_id() -> str:
    """Uses configured target calendar ID for service-account auth, or 'primary' for user OAuth."""
    try:
        from actions.google_auth import get_service_account_credentials, get_target_calendar_id
        if get_service_account_credentials() is not None:
            return get_target_calendar_id()
    except Exception:
        pass
    return "primary"


def _sanitize_calendar_text(text: str, max_len: int = 4000) -> str:
    cleaned = re.sub(r"<[^>]+>", "", str(text or ""))
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", cleaned)
    if len(cleaned) > max_len:
        return cleaned[: max(0, max_len - 3)].rstrip() + "..."
    return cleaned


def _delete_tracker_calendar_event(tracker: dict) -> None:
    """Removes the Google Calendar event associated with a specific tracker without affecting others."""
    try:
        from actions.google_auth import get_calendar_service
        service = get_calendar_service(interactive=False)
        if not service:
            return
        calendar_id = _resolve_calendar_id()
        event_id = tracker.get("calendar_event_id")
        if event_id:
            try:
                service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
                return
            except Exception:
                pass
        tid = str(tracker.get("id") or "").strip()
        if tid:
            q_res = service.events().list(
                calendarId=calendar_id,
                privateExtendedProperty=f"anubis_tracker_id={tid}",
            ).execute()
            for old_item in q_res.get("items", []):
                service.events().delete(calendarId=calendar_id, eventId=old_item["id"]).execute()
    except Exception:
        pass


def _format_calendar_details(
    tracker: dict,
    price: int,
    drop_amount: int = 0,
    airline: Optional[str] = None,
    page_url: Optional[str] = None,
    flight_options: Optional[list[dict]] = None,
    returning_options: Optional[list[dict]] = None,
) -> tuple[str, str]:
    now = datetime.now()
    origin = tracker.get("origin", "Origin")
    destination = tracker.get("destination", "Destination")
    dep_date = tracker.get("best_date") or tracker.get("date", "")
    ret_date = tracker.get("best_return_date") or tracker.get("return_date")
    currency = tracker.get("currency", "CAD")
    best_airline = airline or tracker.get("best_airline", "Unknown")
    baggage_note = tracker.get("baggage_note")

    bag_parts = []
    if tracker.get("carry_on", 0) > 0:
        bag_parts.append(f"{tracker['carry_on']} carry-on")
    if not baggage_note and tracker.get("checked_bags", 0) > 0:
        bag_parts.append(f"{tracker['checked_bags']} checked bag(s)")
    if bag_parts:
        bag_desc = f"Included Bags: {', '.join(bag_parts)}"
    elif baggage_note:
        bag_desc = "Included Bags: Carry-on filter only"
    else:
        bag_desc = "Included Bags: Base fare (0 bags)"

    dates_desc = f"{dep_date} to {ret_date}" if ret_date else f"{dep_date} (One-Way)"
    if tracker.get("mode") == "flexible":
        win_s = tracker.get("window_start", "")
        win_e = tracker.get("window_end", "")
        dates_desc += f" [Best in window {win_s} .. {win_e}]"
    saving_text = f" (Dropped by ${drop_amount}!)" if drop_amount > 0 else " (Target Low Price Deal)"

    opts = [f for f in (flight_options or tracker.get("top_options", [])) if _price_to_int(f.get("price", "999999")) < 999999]
    cheapest = min(opts, key=lambda x: _price_to_int(x["price"])) if opts else None
    nonstops = [f for f in opts if f.get("stops", 0) == 0]
    best_nonstop = min(nonstops, key=lambda x: _price_to_int(x["price"])) if nonstops else None

    if cheapest and best_nonstop and cheapest != best_nonstop:
        c_price = _price_to_int(cheapest["price"])
        ns_price = _price_to_int(best_nonstop["price"])
        cal_title = f"✈️ Flight Deal: {origin} → {destination} (From ${c_price} | Nonstop ${ns_price} {currency})"
    else:
        cal_title = f"✈️ Flight Deal: {origin} → {destination} (${price} {currency})"

    lines = [
        "🎯 Low Price Flight Notification from Anubis",
        "",
        f"• Route: {origin} to {destination}",
        f"• Travel Dates: {dates_desc}",
        f"• Lowest Fare: ${price} {currency}{saving_text}",
        f"• Airline: {best_airline}",
        f"• {bag_desc}",
    ]
    if baggage_note:
        lines.append(f"• Baggage Note: {baggage_note}")
    lines.append(f"• Detected: {now.strftime('%A, %b %d at %I:%M %p')}")

    if tracker.get("price_band_low") and tracker.get("price_band_high"):
        lines.append(f"• Window Low Price Band: ${tracker['price_band_low']} – ${tracker['price_band_high']} {currency}")

    if opts:
        lines.append("")
        lines.append("────────────────────────────────────────")
        lines.append("🏆 TOP FLIGHT OPTIONS BREAKDOWN:")
        lines.append("")

        seen_keys = set()
        count = 0
        for f in opts:
            p_val = _price_to_int(f.get("price", "999999"))
            f_air = f.get("airline", "Airline")
            dep_t = f.get("departure", "")
            arr_t = f.get("arrival", "")
            stops = f.get("stops", 0)
            stops_str = "Nonstop" if stops == 0 else f"{stops} stop{'s' if stops > 1 else ''}"
            dur = f.get("duration", "")

            key = (f_air, p_val, dep_t)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            count += 1

            if f == cheapest:
                badge = "🥇 Lowest Fare"
            elif f == best_nonstop:
                badge = "⚡ Best Nonstop"
            else:
                badge = f"Option {count}"

            lines.append(f"{badge}: {f_air} — ${p_val} {currency}")
            lines.append(f"   • Flight: {dep_t} → {arr_t} ({dur}, {stops_str})")
            if f.get("layover"):
                lines.append(f"   • Layovers: {f['layover']}")

            if returning_options and count == 1:
                ret0 = returning_options[0]
                r_air = ret0.get("airline", f_air)
                r_dep = ret0.get("departure", "")
                r_arr = ret0.get("arrival", "")
                r_stops = "Nonstop" if ret0.get("stops", 0) == 0 else f"{ret0.get('stops')} stop(s)"
                lines.append(f"   • Return Leg: {r_air} {r_dep} → {r_arr} ({r_stops})")

            lines.append("")
            if count >= 4:
                break

        lines.append("────────────────────────────────────────")

    link = page_url or tracker.get("best_page_url")
    if link:
        lines.append(f"🔗 Google Flights Booking Link:\n{link}")

    return _sanitize_calendar_text(cal_title, max_len=500), _sanitize_calendar_text("\n".join(lines), max_len=4000)


def sync_price_drop_to_calendar(
    tracker: dict,
    price: int,
    drop_amount: int = 0,
    airline: Optional[str] = None,
    page_url: Optional[str] = None,
    flight_options: Optional[list[dict]] = None,
    returning_options: Optional[list[dict]] = None,
) -> tuple[bool, str]:
    """Creates or idempotently patches a Google Calendar event for a tracked flight deal."""
    try:
        from actions.google_auth import get_calendar_service
        service = get_calendar_service(interactive=False)
        if not service:
            return False, "Google Calendar is not connected."

        calendar_id = _resolve_calendar_id()
        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

        cal_title, cal_desc = _format_calendar_details(
            tracker=tracker,
            price=price,
            drop_amount=drop_amount,
            airline=airline,
            page_url=page_url,
            flight_options=flight_options,
            returning_options=returning_options,
        )

        body = {
            "summary": cal_title,
            "description": cal_desc,
            "start": {"date": today_str},
            "end": {"date": tomorrow_str},
            "extendedProperties": {
                "private": {
                    "anubis_tracker_id": str(tracker.get("id") or ""),
                }
            },
        }

        existing_event_id = tracker.get("calendar_event_id")
        if existing_event_id:
            try:
                updated = service.events().patch(
                    calendarId=calendar_id,
                    eventId=existing_event_id,
                    body=body,
                ).execute()
                print(f"[FlightTracker] 📅 Patched flight deal (${price}) in Google Calendar on {today_str}: {cal_title}")
                return True, updated.get("htmlLink", "")
            except Exception as pe:
                status = getattr(getattr(pe, "resp", None), "status", None)
                err_str = str(pe)
                if status not in (404, 410) and "404" not in err_str and "410" not in err_str:
                    raise

        created = service.events().insert(calendarId=calendar_id, body=body).execute()
        if created.get("id"):
            tracker["calendar_event_id"] = created["id"]
        print(f"[FlightTracker] 📅 Synced flight deal (${price}) to Google Calendar on {today_str}: {cal_title}")
        return True, created.get("htmlLink", "")
    except Exception as e:
        print(f"[FlightTracker] ⚠️ Calendar sync error: {e}")
        return False, str(e)


def _select_best_candidate(
    outbound: list[dict],
    returning: list[dict],
    trip_type: str,
    airline: Optional[str],
) -> tuple[dict, int, str, Optional[dict]]:
    pool = returning if (trip_type == "round_trip" and returning) else outbound
    candidates = [f for f in pool if _price_to_int(f.get("price")) < 999999]
    if airline and candidates:
        pref = [f for f in candidates if airline.lower() in f.get("airline", "").lower()]
        if pref:
            candidates = pref
    best_candidate = min(candidates, key=lambda x: _price_to_int(x.get("price"))) if candidates else {}
    price_int = _price_to_int(best_candidate.get("price", 999999))
    best_airline = best_candidate.get("airline") or (airline or "Unknown")

    nonstops = [f for f in pool if f.get("stops", 0) == 0 and _price_to_int(f.get("price")) < 999999]
    best_nonstop = min(nonstops, key=lambda x: _price_to_int(x.get("price"))) if nonstops else None
    return best_candidate, price_int, best_airline, best_nonstop


def add_flight_tracker(
    origin: str,
    destination: str,
    date: str = "",
    return_date: Optional[str] = None,
    end_date: Optional[str] = None,
    carry_on: int = 0,
    checked_bags: int = 0,
    airline: Optional[str] = None,
    cabin: str = "economy",
    passengers: int = 1,
    mode: str = "exact",
    trip_type: Optional[str] = None,
    date_end: Optional[str] = None,
    search_month: Optional[str] = None,
    end_month: Optional[str] = None,
    trip_days: Optional[int | str] = None,
    currency: str = "CAD",
    on_progress: Optional[Callable[[str], None]] = None,
    preferred_window: Optional[str] = None,
) -> dict:
    """Creates and persists a new exact-date or flexible-range flight price tracker."""
    if not origin or not destination:
        return {"status": "error", "message": "Please provide both origin and destination to track flights."}

    norm_origin, _ = _normalize_location(origin)
    norm_dest, dest_note = _normalize_location(destination)
    if norm_origin.upper() == norm_dest.upper():
        return {"status": "error", "message": "Origin and destination cannot be the same airport."}
    curr = (currency or "CAD").strip().upper()

    eff_pref = _normalize_preferred_window_safe(preferred_window)
    if eff_pref is None:
        eff_pref = _extract_preferred_window_safe(search_month, end_month, date, date_end)

    is_flexible = bool(
        str(mode or "").strip().lower() == "flexible"
        or search_month
        or end_month
        or date_end
    )

    baggage_note: Optional[str] = None
    provider_name: Optional[str] = None
    price_ranges: list[dict[str, Any]] = []
    discounts: list[dict[str, Any]] = []

    try:
        if is_flexible:
            resolved = _resolve_search_window({
                "mode": "range",
                "date": date,
                "date_end": date_end,
                "return_date": return_date,
                "search_month": search_month,
                "end_month": end_month,
                "trip_type": trip_type,
                "trip_days": trip_days,
            })
            if resolved["kind"] in ("clarification_needed", "error"):
                return {"status": resolved["kind"], "message": resolved["message"]}

            win_start = resolved["window_start"]
            win_end = resolved["window_end"]
            eff_trip_type = resolved["trip_type"]
            durations = resolved["durations"]
            chosen_trip_days = durations[0] if durations else None

            if on_progress:
                on_progress(f"[FlightTracker] Scanning baseline fares for {norm_origin} → {norm_dest} ({win_start} to {win_end})...")

            scan_res = _scan_flexible_range_compat(
                origin=norm_origin,
                destination=norm_dest,
                window_start=win_start,
                window_end=win_end,
                durations=[chosen_trip_days],
                trip_type=eff_trip_type,
                passengers=passengers,
                cabin=cabin,
                carry_on=carry_on,
                checked_bags=checked_bags,
                airline=airline,
                currency=curr,
                on_progress=on_progress,
                verify_best=False,
                is_poll=False,
                preferred_window=eff_pref,
            )
            provider_name = scan_res.get("provider") or ("serpapi" if get_serpapi_key() else "playwright")
            baggage_note = scan_res.get("baggage_note")

            if not scan_res.get("durations"):
                return {
                    "status": "error",
                    "message": f"Could not find priced flights from {norm_origin} to {norm_dest} in {win_start} to {win_end}.",
                }

            dur_entry = scan_res["durations"][0]
            vb = dur_entry["verified_best"]
            raw_ranges = dur_entry.get("price_ranges") or scan_res.get("price_ranges")
            if isinstance(raw_ranges, list) and raw_ranges:
                price_ranges = (
                    [{**b, "selected": str(b.get("bucket") or "").lower() == eff_pref} for b in raw_ranges]
                    if eff_pref
                    else list(raw_ranges)
                )
            else:
                price_ranges = _compute_price_ranges_safe(
                    dur_entry.get("daily_fares") or {},
                    win_start,
                    win_end,
                    trip_days=chosen_trip_days,
                    preferred_window=eff_pref,
                )

            selected_bucket = next(
                (
                    b for b in price_ranges
                    if isinstance(b, dict)
                    and (b.get("selected") or (eff_pref and str(b.get("bucket") or "").lower() == eff_pref))
                    and b.get("best_date")
                    and b.get("min_price") is not None
                ),
                None,
            )
            if eff_pref and selected_bucket is not None:
                dep_date = selected_bucket["best_date"]
                ret_date = selected_bucket.get("best_return_date")
                if ret_date is None and eff_trip_type == "round_trip" and chosen_trip_days:
                    ret_date = (
                        datetime.strptime(dep_date, "%Y-%m-%d") + timedelta(days=int(chosen_trip_days))
                    ).strftime("%Y-%m-%d")
                baseline_price = int(selected_bucket["min_price"])
                if vb.get("date") == dep_date:
                    outbound = vb.get("outbound", [])
                    returning = vb.get("returning", [])
                    page_url = vb.get("page_url") or _build_google_flights_url(
                        norm_origin,
                        norm_dest,
                        dep_date,
                        return_date=None if eff_trip_type == "one_way" else ret_date,
                        passengers=passengers,
                        cabin=cabin,
                        trip_type=eff_trip_type,
                        currency=curr,
                    )
                    best_airline = vb.get("airline") or airline or "Available airline"
                else:
                    outbound = []
                    returning = []
                    page_url = _build_google_flights_url(
                        norm_origin,
                        norm_dest,
                        dep_date,
                        return_date=None if eff_trip_type == "one_way" else ret_date,
                        passengers=passengers,
                        cabin=cabin,
                        trip_type=eff_trip_type,
                        currency=curr,
                    )
                    best_airline = airline or "Available airline"
            else:
                dep_date = vb["date"]
                ret_date = vb.get("return_date")
                outbound = vb.get("outbound", [])
                returning = vb.get("returning", [])
                page_url = vb.get("page_url") or _build_google_flights_url(
                    norm_origin,
                    norm_dest,
                    dep_date,
                    return_date=None if eff_trip_type == "one_way" else ret_date,
                    passengers=passengers,
                    cabin=cabin,
                    trip_type=eff_trip_type,
                    currency=curr,
                )
                vb_price = vb.get("price_int")
                baseline_price = int(vb_price) if isinstance(vb_price, (int, float)) and vb_price < 999999 else dur_entry["price_min"]
                best_airline = vb.get("airline") or airline or "Available airline"

            price_band_low = dur_entry["price_min"]
            price_band_high = dur_entry["price_low_ceiling"]
            discounts = _match_tracker_discounts(best_airline, [o.get("airline", "") for o in (outbound or [])], airline)
            itinerary_desc = (
                f"Best in window {win_start}..{win_end}: {dep_date}"
                + (f" to {ret_date}" if ret_date else " (one-way)")
                + f" on {best_airline} (${baseline_price} {curr})"
            )
            expires_at = f"{_parse_date(end_date)}T23:59:59" if end_date else f"{win_end}T23:59:59"
            tracker_mode = "flexible"
        else:
            resolved = _resolve_search_window({
                "mode": "exact",
                "date": date,
                "return_date": return_date,
                "trip_type": trip_type,
            })
            if resolved["kind"] == "error":
                return {"status": "error", "message": resolved["message"]}

            dep_date = resolved["date"]
            ret_date = resolved["return_date"]
            eff_trip_type = resolved["trip_type"]
            win_start = dep_date
            win_end = ret_date or dep_date
            chosen_trip_days = None
            price_band_low = None
            price_band_high = None
            tracker_mode = "exact"

            if end_date:
                parsed_end = _parse_date(end_date)
                expires_at = f"{parsed_end}T23:59:59"
            elif ret_date:
                expires_at = f"{ret_date}T23:59:59"
            else:
                expires_at = f"{dep_date}T23:59:59"

            if on_progress:
                on_progress(
                    f"[FlightTracker] Checking baseline {eff_trip_type.replace('_', '-')} fare for "
                    f"{norm_origin} → {norm_dest} ({dep_date})..."
                )

            _LAST_PROVIDER_LOCAL.provider = None
            outbound, returning, page_url, baggage_note = search_flights(
                origin=norm_origin,
                destination=norm_dest,
                date=dep_date,
                return_date=ret_date,
                passengers=passengers,
                cabin=cabin,
                carry_on=carry_on,
                checked_bags=checked_bags,
                airline=airline,
                trip_type=eff_trip_type,
                currency=curr,
                fetch_return_legs=False,
                is_poll=False,
            )
            provider_name = getattr(_LAST_PROVIDER_LOCAL, "provider", None) or (
                "serpapi" if get_serpapi_key() else "playwright"
            )

            best_candidate, baseline_price, best_airline, best_nonstop = _select_best_candidate(
                outbound, returning, eff_trip_type, airline
            )
            if baseline_price >= 999999:
                return {
                    "status": "error",
                    "message": f"Could not retrieve a valid baseline fare for {norm_origin} to {norm_dest} on {dep_date}.",
                }

            itinerary_desc = (
                f"{best_airline} {best_candidate.get('departure', '')}-{best_candidate.get('arrival', '')} "
                f"({best_candidate.get('duration', '')})"
            )
            if best_nonstop and best_nonstop != best_candidate:
                itinerary_desc += f"; Nonstop: {best_nonstop.get('airline')} at {best_nonstop.get('price')}"
            discounts = _match_tracker_discounts(best_airline, [o.get("airline", "") for o in (outbound or [])], airline)
    except FlightQuotaExceededError as qe:
        return {"status": "error", "message": str(qe)}

    now = datetime.now()
    data = _load_data()
    tracker_id = f"ft_{uuid.uuid4().hex[:8]}"
    tracker = {
        "id": tracker_id,
        "status": "ACTIVE",
        "mode": tracker_mode,
        "trip_type": eff_trip_type,
        "provider": provider_name,
        "baggage_note": baggage_note,
        "created_at": now.isoformat(),
        "expires_at": expires_at,
        "poll_times": ["17:00", "20:30"],
        "origin": norm_origin,
        "destination": norm_dest,
        "date": dep_date,
        "return_date": ret_date,
        "window_start": win_start,
        "window_end": win_end,
        "trip_days": chosen_trip_days,
        "preferred_window": eff_pref if tracker_mode == "flexible" else None,
        "price_ranges": price_ranges if tracker_mode == "flexible" else [],
        "discounts": discounts,
        "best_date": dep_date,
        "best_return_date": ret_date,
        "price_band_low": price_band_low,
        "price_band_high": price_band_high,
        "best_page_url": page_url,
        "passengers": passengers,
        "cabin": cabin,
        "carry_on": carry_on,
        "checked_bags": checked_bags,
        "airline": airline,
        "baseline_price": baseline_price,
        "lowest_seen_price": baseline_price,
        "currency": curr,
        "best_airline": best_airline,
        "itinerary": itinerary_desc,
        "top_options": outbound[:5],
        "history": [
            {
                "timestamp": now.isoformat(),
                "price": baseline_price,
                "airline": best_airline,
                "best_date": dep_date,
                "best_return_date": ret_date,
                "price_dropped": False,
            }
        ],
        "last_polled": now.isoformat(),
        "last_alerted": None,
        "calendar_event_id": None,
    }

    data["trackers"].append(tracker)
    _save_data(data)

    try:
        ok_cal, _ = sync_price_drop_to_calendar(
            tracker=tracker,
            price=baseline_price,
            drop_amount=0,
            airline=best_airline,
            page_url=page_url,
            flight_options=outbound,
            returning_options=returning,
        )
        if ok_cal and tracker.get("calendar_event_id"):
            _save_data(data)
    except Exception as ce:
        print(f"[FlightTracker] ⚠️ Calendar sync notice: {ce}")

    bag_str = _format_baggage_summary(carry_on, checked_bags, baggage_note=baggage_note)
    route_prefix = f"Using gateway {dest_note}. " if dest_note else ""
    note_suffix = f" {baggage_note}" if baggage_note else ""
    if tracker_mode == "flexible":
        dur_desc = "one-way" if eff_trip_type == "one_way" else f"{chosen_trip_days}-day round-trip"
        best_span = f"{dep_date} to {ret_date}" if ret_date else dep_date
        pref_desc = f" (preferred window: {eff_pref})" if eff_pref else ""
        ranges_summary = _format_price_ranges_summary(price_ranges, currency=curr, preferred_window=eff_pref)
        ranges_part = f" Price ranges: {ranges_summary}." if ranges_summary else ""
        disc_spoken = format_discounts_spoken(discounts, max_items=1) if discounts else ""
        disc_part = f" {disc_spoken}" if disc_spoken else ""
        msg = (
            f"{route_prefix}Tracking flexible {dur_desc} flights from {norm_origin} to {norm_dest} "
            f"between {win_start} and {win_end}{pref_desc}{bag_str}. Current lowest price band is "
            f"${price_band_low}–${price_band_high} {curr}, with the best fare at "
            f"${baseline_price} {curr} ({best_span} on {best_airline}).{ranges_part} "
            f"I'll poll at 5:00 PM and 8:30 PM until {expires_at[:10]} and alert you if prices drop.{disc_part}{note_suffix}"
        )
    else:
        trip_desc = f"{dep_date} to {ret_date}" if ret_date else f"{dep_date} (one-way)"
        msg = (
            f"{route_prefix}Tracking {eff_trip_type.replace('_', '-')} flights from {norm_origin} to {norm_dest} "
            f"({trip_desc}){bag_str}. Baseline price is ${baseline_price} {curr} on {best_airline}. "
            f"I'll poll at 5:00 PM and 8:30 PM until {expires_at[:10]} and alert you immediately if the price drops.{note_suffix}"
        )

    return {"status": "success", "tracker": tracker, "message": msg}


def get_active_trackers() -> list[dict]:
    """Returns all active, non-expired flight trackers, auto-expiring stale ones."""
    data = _load_data()
    now = datetime.now()
    active = []
    modified = False

    for t in data.get("trackers", []):
        if t.get("status") != "ACTIVE":
            continue

        expires_at = t.get("expires_at", "")
        try:
            exp_dt = datetime.fromisoformat(expires_at)
            if now > exp_dt:
                t["status"] = "EXPIRED"
                modified = True
                print(f"[FlightTracker] ⏳ Tracker {t['id']} expired on {expires_at[:10]}.")
                continue
        except Exception:
            pass

        active.append(t)

    if modified:
        _save_data(data)

    return active


def poll_tracker(tracker: dict, is_poll: bool = True) -> Optional[dict]:
    """
    Executes a single provider poll (exact or flexible) for a given tracker.
    Returns an alert dict if the price dropped below lowest_seen_price.
    Lets FlightQuotaExceededError propagate cleanly to the caller.
    """
    now = datetime.now()
    today_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    t_id = tracker["id"]
    tracker_mode = tracker.get("mode", "exact")
    eff_trip_type = tracker.get("trip_type") or ("round_trip" if tracker.get("return_date") else "one_way")
    curr = tracker.get("currency", "CAD")

    norm_origin, _ = _normalize_location(tracker.get("origin", ""))
    norm_dest, _ = _normalize_location(tracker.get("destination", ""))

    best_date = tracker.get("best_date") or tracker.get("date")
    best_ret_date = tracker.get("best_return_date") or tracker.get("return_date")
    price_band_low = tracker.get("price_band_low")
    price_band_high = tracker.get("price_band_high")
    prev_lowest = tracker.get("lowest_seen_price", tracker.get("baseline_price", 999999))
    baggage_note: Optional[str] = tracker.get("baggage_note")
    provider_name: Optional[str] = tracker.get("provider")
    outbound: list[dict] = []
    returning: list[dict] = []
    page_url = ""
    verified_failed = False

    price_ranges: list[dict[str, Any]] = list(tracker.get("price_ranges") or [])
    pref_window = _normalize_preferred_window_safe(tracker.get("preferred_window"))

    if tracker_mode == "flexible":
        win_start_dt = max(today_dt, datetime.strptime(tracker["window_start"], "%Y-%m-%d"))
        win_end_dt = datetime.strptime(tracker["window_end"], "%Y-%m-%d")
        if win_end_dt < win_start_dt:
            return None
        ok, clamped_end, _ = _check_booking_horizon(win_start_dt, win_end_dt, today=today_dt)
        if not ok:
            return None
        if clamped_end is not None:
            win_end_dt = clamped_end

        eff_win_start = win_start_dt.strftime("%Y-%m-%d")
        eff_win_end = win_end_dt.strftime("%Y-%m-%d")

        scan_res = _scan_flexible_range_compat(
            origin=norm_origin,
            destination=norm_dest,
            window_start=eff_win_start,
            window_end=eff_win_end,
            durations=[tracker.get("trip_days")],
            trip_type=eff_trip_type,
            passengers=tracker.get("passengers", 1),
            cabin=tracker.get("cabin", "economy"),
            carry_on=tracker.get("carry_on", 0),
            checked_bags=tracker.get("checked_bags", 0),
            airline=tracker.get("airline"),
            currency=curr,
            verify_best=False,
            is_poll=is_poll,
            preferred_window=pref_window,
        )
        if scan_res.get("provider"):
            provider_name = scan_res["provider"]
        if scan_res.get("baggage_note") is not None:
            baggage_note = scan_res["baggage_note"]

        if not scan_res.get("durations"):
            print(f"[FlightTracker] ⚠️ Flexible poll returned no priced dates for {t_id}")
            return None

        d_entry = scan_res["durations"][0]
        vb = d_entry["verified_best"]
        price_band_low = d_entry["price_min"]
        price_band_high = d_entry["price_low_ceiling"]

        raw_ranges = d_entry.get("price_ranges") or scan_res.get("price_ranges")
        if isinstance(raw_ranges, list) and raw_ranges:
            price_ranges = (
                [{**b, "selected": str(b.get("bucket") or "").lower() == pref_window} for b in raw_ranges]
                if pref_window
                else list(raw_ranges)
            )
        else:
            price_ranges = _compute_price_ranges_safe(
                d_entry.get("daily_fares") or {},
                eff_win_start,
                eff_win_end,
                trip_days=tracker.get("trip_days"),
                preferred_window=pref_window,
            )

        best_date = vb["date"]
        best_ret_date = vb.get("return_date")
        vb_price = vb.get("price_int")
        if vb_price is None or _price_to_int(vb_price) >= 999999:
            vb_price = _price_to_int(vb.get("price"))
        current_price = (
            int(vb_price)
            if isinstance(vb_price, (int, float)) and not isinstance(vb_price, bool) and 0 < vb_price < 999999
            else d_entry["price_min"]
        )
        current_airline = vb.get("airline") or tracker.get("best_airline") or tracker.get("airline") or "Available airline"
        outbound = vb.get("outbound") or []
        returning = vb.get("returning") or []
        page_url = vb.get("page_url") or _build_google_flights_url(
            norm_origin,
            norm_dest,
            best_date,
            return_date=None if eff_trip_type == "one_way" else best_ret_date,
            passengers=tracker.get("passengers", 1),
            cabin=tracker.get("cabin", "economy"),
            trip_type=eff_trip_type,
            currency=curr,
        )
    else:
        _LAST_PROVIDER_LOCAL.provider = None
        outbound, returning, page_url, exact_bag_note = search_flights(
            origin=norm_origin,
            destination=norm_dest,
            date=tracker["date"],
            return_date=tracker.get("return_date"),
            passengers=tracker.get("passengers", 1),
            cabin=tracker.get("cabin", "economy"),
            carry_on=tracker.get("carry_on", 0),
            checked_bags=tracker.get("checked_bags", 0),
            airline=tracker.get("airline"),
            trip_type=eff_trip_type,
            currency=curr,
            fetch_return_legs=False,
            is_poll=is_poll,
        )
        if getattr(_LAST_PROVIDER_LOCAL, "provider", None):
            provider_name = _LAST_PROVIDER_LOCAL.provider
        if exact_bag_note is not None:
            baggage_note = exact_bag_note

        _, current_price, current_airline, _ = _select_best_candidate(
            outbound, returning, eff_trip_type, tracker.get("airline")
        )

        # On a real drop for round-trip flights, optionally fetch return legs if departure_token is present
        if (
            current_price < prev_lowest
            and eff_trip_type == "round_trip"
            and tracker.get("return_date")
            and not returning
            and any(c.get("departure_token") for c in outbound)
        ):
            try:
                rt_out, rt_ret, rt_url, _ = search_flights(
                    origin=norm_origin,
                    destination=norm_dest,
                    date=tracker["date"],
                    return_date=tracker.get("return_date"),
                    passengers=tracker.get("passengers", 1),
                    cabin=tracker.get("cabin", "economy"),
                    carry_on=tracker.get("carry_on", 0),
                    checked_bags=tracker.get("checked_bags", 0),
                    airline=tracker.get("airline"),
                    trip_type=eff_trip_type,
                    currency=curr,
                    fetch_return_legs=True,
                    is_poll=is_poll,
                )
                if rt_out:
                    outbound = rt_out
                if rt_ret:
                    returning = rt_ret
                    _, current_price, current_airline, _ = _select_best_candidate(
                        outbound, returning, eff_trip_type, tracker.get("airline")
                    )
                if rt_url:
                    page_url = rt_url
            except FlightQuotaExceededError:
                pass

    if current_price >= 999999:
        print(f"[FlightTracker] ⚠️ Could not extract valid price for tracker {t_id}")
        return None

    price_dropped = (not verified_failed) and (current_price < prev_lowest)
    drop_amount = prev_lowest - current_price if price_dropped else 0

    matched_discounts = _match_tracker_discounts(
        current_airline,
        tracker.get("best_airline"),
        tracker.get("airline"),
        [o.get("airline", "") for o in (outbound or tracker.get("top_options") or [])],
    )
    eff_discounts = matched_discounts if matched_discounts else list(tracker.get("discounts") or [])

    data = _load_data()
    alert_info = None

    for t in data.get("trackers", []):
        if t["id"] == t_id:
            t["last_polled"] = now.isoformat()
            if provider_name:
                t["provider"] = provider_name
            if baggage_note is not None:
                t["baggage_note"] = baggage_note
            if outbound:
                t["top_options"] = outbound[:5]
            if page_url:
                t["best_page_url"] = page_url
            t["discounts"] = eff_discounts
            if tracker_mode == "flexible":
                if price_dropped or not t.get("best_date"):
                    t["date"] = best_date
                    t["return_date"] = best_ret_date
                    t["best_date"] = best_date
                    t["best_return_date"] = best_ret_date
                t["price_band_low"] = price_band_low
                t["price_band_high"] = price_band_high
                t["price_ranges"] = price_ranges

            t["history"].append({
                "timestamp": now.isoformat(),
                "price": current_price,
                "airline": current_airline,
                "best_date": best_date,
                "best_return_date": best_ret_date,
                "price_dropped": price_dropped,
                "drop_amount": drop_amount,
            })

            if price_dropped:
                t["lowest_seen_price"] = current_price
                t["best_airline"] = current_airline
                t["last_alerted"] = now.isoformat()

                eff_bag_note = t.get("baggage_note")
                bag_parts = []
                if t.get("carry_on", 0) > 0:
                    bag_parts.append(f"{t['carry_on']} carry-on")
                if not eff_bag_note and t.get("checked_bags", 0) > 0:
                    bag_parts.append(f"{t['checked_bags']} checked bag(s)")
                bag_str = f" (includes {' and '.join(bag_parts)})" if bag_parts else ""
                bag_suffix = f" {eff_bag_note}" if eff_bag_note else ""
                date_note = f" for {best_date}" + (f" to {best_ret_date}" if best_ret_date else "")
                ranges_summary = (
                    _format_price_ranges_summary(price_ranges, currency=curr, preferred_window=t.get("preferred_window"))
                    if tracker_mode == "flexible" and price_ranges
                    else ""
                )
                ranges_line = f"\nPrice ranges: {ranges_summary}" if ranges_summary else ""
                ranges_spoken = f" Price ranges: {ranges_summary}." if ranges_summary else ""

                alert_title = f"✈️ Flight Price Drop: ${current_price} {curr}"
                alert_body = (
                    f"{t['origin']} → {t['destination']}{date_note} on {current_airline} dropped by ${drop_amount}!\n"
                    f"New price: ${current_price} {curr}{bag_str}.{ranges_line}{bag_suffix}"
                )
                spoken_alert = (
                    f"Flight price alert: Fares from {t['origin']} to {t['destination']}{date_note} "
                    f"dropped by ${drop_amount} down to ${current_price} {curr} on {current_airline}{bag_str}.{ranges_spoken}{bag_suffix}"
                )

                _send_desktop_notification(alert_title, alert_body)

                alert_info = {
                    "tracker_id": t_id,
                    "origin": t["origin"],
                    "destination": t["destination"],
                    "old_price": prev_lowest,
                    "new_price": current_price,
                    "drop_amount": drop_amount,
                    "airline": current_airline,
                    "best_date": best_date,
                    "best_return_date": best_ret_date,
                    "currency": curr,
                    "preferred_window": t.get("preferred_window"),
                    "price_ranges": price_ranges if tracker_mode == "flexible" else (t.get("price_ranges") or []),
                    "discounts": eff_discounts,
                    "spoken_alert": spoken_alert,
                }

            try:
                cal_price = current_price if price_dropped else t.get("lowest_seen_price", current_price)
                cal_airline = current_airline if price_dropped else t.get("best_airline", current_airline)
                sync_price_drop_to_calendar(
                    tracker=t,
                    price=cal_price,
                    drop_amount=drop_amount if price_dropped else 0,
                    airline=cal_airline,
                    page_url=page_url or t.get("best_page_url"),
                    flight_options=outbound or t.get("top_options"),
                    returning_options=returning,
                )
            except Exception as ce:
                print(f"[FlightTracker] ⚠️ Calendar sync notice: {ce}")

            break

    _save_data(data)
    return alert_info


def poll_all_active_trackers(is_poll: bool = True) -> list[dict]:
    """Polls all active trackers and returns a list of price drop alerts."""
    active = get_active_trackers()
    if not active:
        return []

    print(f"[FlightTracker] ⏰ Polling {len(active)} active flight tracker(s)...")
    alerts = []
    for t in active:
        try:
            alert = poll_tracker(t, is_poll=is_poll)
            if alert:
                alerts.append(alert)
        except FlightQuotaExceededError as qe:
            print(f"[FlightTracker] ⏸️ Poll stopped due to quota: {qe}")
            break
        except Exception as e:
            print(f"[FlightTracker] ❌ Error polling tracker {t.get('id')}: {e}")

    return alerts


def serialize_tracker(t: dict) -> dict:
    """Converts a persisted flight tracker record into a JSON-safe summary dict for API consumers."""
    baseline = t.get("baseline_price")
    lowest = t.get("lowest_seen_price", baseline)
    drop_total = 0
    if isinstance(baseline, (int, float)) and isinstance(lowest, (int, float)):
        drop_total = max(0, int(baseline) - int(lowest))
    trip_type = t.get("trip_type", "round_trip" if t.get("return_date") else "one_way")
    origin = t.get("origin", "")
    destination = t.get("destination", "")
    best_date = t.get("best_date") or t.get("date", "")
    best_return_date = t.get("best_return_date") or t.get("return_date")
    currency = t.get("currency", "CAD")
    passengers = int(t.get("passengers") or 1)
    cabin = str(t.get("cabin") or "economy")

    best_page_url = t.get("best_page_url")
    if not best_page_url and origin and destination and best_date:
        try:
            best_page_url = _build_google_flights_url(
                origin,
                destination,
                best_date,
                return_date=None if trip_type == "one_way" else best_return_date,
                passengers=passengers,
                cabin=cabin,
                trip_type=trip_type,
                currency=currency,
            )
        except Exception:
            best_page_url = None

    return {
        "id": t.get("id", ""),
        "status": t.get("status", "ACTIVE"),
        "mode": t.get("mode", "exact"),
        "trip_type": trip_type,
        "provider": t.get("provider"),
        "baggage_note": t.get("baggage_note"),
        "origin": origin,
        "destination": destination,
        "date": t.get("date", ""),
        "return_date": t.get("return_date"),
        "window_start": t.get("window_start") or t.get("date", ""),
        "window_end": t.get("window_end") or t.get("return_date") or t.get("date", ""),
        "trip_days": t.get("trip_days"),
        "best_date": best_date,
        "best_return_date": best_return_date,
        "baseline_price": baseline,
        "lowest_seen_price": lowest,
        "price_drop_total": drop_total,
        "price_band_low": t.get("price_band_low"),
        "price_band_high": t.get("price_band_high"),
        "currency": currency,
        "best_airline": t.get("best_airline", "Unknown"),
        "best_page_url": best_page_url,
        "itinerary": t.get("itinerary", ""),
        "carry_on": t.get("carry_on", 0),
        "checked_bags": t.get("checked_bags", 0),
        "cabin": cabin,
        "passengers": passengers,
        "poll_times": t.get("poll_times", ["17:00", "20:30"]),
        "last_polled": t.get("last_polled"),
        "last_alerted": t.get("last_alerted"),
        "expires_at": t.get("expires_at", ""),
        "created_at": t.get("created_at", ""),
        "history_count": len(t.get("history", []) or []),
        "preferred_window": t.get("preferred_window"),
        "price_ranges": t.get("price_ranges") or [],
        "discounts": t.get("discounts") or [],
    }


def list_flight_trackers_structured(include_expired: bool = False) -> list[dict]:
    """Returns JSON-ready flight trackers, auto-expiring stale ones first."""
    get_active_trackers()
    data = _load_data()
    trackers = data.get("trackers", [])
    if not include_expired:
        trackers = [t for t in trackers if t.get("status") == "ACTIVE"]
    ordered = sorted(
        trackers,
        key=lambda t: (0 if t.get("status") == "ACTIVE" else 1, -(datetime.fromisoformat(t["created_at"]).timestamp() if t.get("created_at") else 0.0)),
    )
    return [serialize_tracker(t) for t in ordered]


def cancel_flight_tracker_by_id(tracker_id: str) -> dict:
    """Cancels an active flight tracker by exact tracker ID."""
    tid = (tracker_id or "").strip()
    if not tid:
        return {"ok": False, "message": "Missing tracker_id."}

    data = _load_data()
    for t in data.get("trackers", []):
        if t.get("id") == tid and t.get("status") == "ACTIVE":
            t["status"] = "CANCELLED"
            route = f"{t.get('origin', '')} → {t.get('destination', '')}".strip()
            _delete_tracker_calendar_event(t)
            _save_data(data)
            return {
                "ok": True,
                "tracker_id": tid,
                "route": route,
                "message": f"Stopped flight tracking for {route} ({tid}).",
            }

    return {"ok": False, "tracker_id": tid, "message": f"No active flight tracker found with id '{tid}'."}


def list_flight_trackers(include_expired: bool = False) -> str:
    """Returns human-readable text listing all tracked flights."""
    get_active_trackers()
    data = _load_data()
    trackers = data.get("trackers", [])
    if not include_expired:
        trackers = [t for t in trackers if t.get("status") == "ACTIVE"]

    if not trackers:
        return "You have no active flight price trackers, sir."

    lines = ["Here are your active flight price trackers, sir:"]
    for i, t in enumerate(trackers, 1):
        bags = []
        if t.get("carry_on", 0) > 0:
            bags.append(f"{t['carry_on']} carry-on")
        if t.get("checked_bags", 0) > 0:
            bags.append(f"{t['checked_bags']} checked")
        bag_str = f" with {', '.join(bags)}" if bags else ""
        curr = t.get("currency", "CAD")
        exp_str = t.get("expires_at", "")[:10]

        if t.get("mode") == "flexible":
            dur_str = "one-way" if t.get("trip_type") == "one_way" else f"{t.get('trip_days', '?')}-day RT"
            best_d = t.get("best_date") or t.get("date")
            best_r = t.get("best_return_date") or t.get("return_date")
            best_span = f"{best_d} to {best_r}" if best_r else best_d
            pref_win = t.get("preferred_window")
            pref_str = f", preferred: {pref_win}" if pref_win else ""
            ranges_txt = _format_price_ranges_summary(
                t.get("price_ranges") or [],
                currency=curr,
                preferred_window=pref_win,
            )
            ranges_part = f" Ranges: {ranges_txt}." if ranges_txt else ""
            lines.append(
                f"{i}. {t['origin']} to {t['destination']} ({dur_str}, window {t.get('window_start')} to {t.get('window_end')}{pref_str}){bag_str}. "
                f"Lowest seen: ${t.get('lowest_seen_price', t.get('baseline_price'))} {curr} on {t.get('best_airline')} ({best_span}).{ranges_part} "
                f"Tracking until {exp_str}."
            )
        else:
            ret_str = f" returning {t['return_date']}" if t.get("return_date") else " (one-way)"
            lines.append(
                f"{i}. {t['origin']} to {t['destination']} on {t['date']}{ret_str}{bag_str}. "
                f"Lowest price seen: ${t.get('lowest_seen_price', t.get('baseline_price'))} {curr} ({t.get('best_airline')}). "
                f"Tracking active until {exp_str}."
            )

    return "\n".join(lines)


def cancel_flight_tracker(origin: str = "", destination: str = "") -> str:
    """Cancels tracking for a specific route or all active flight trackers."""
    data = _load_data()
    active_trackers = [t for t in data.get("trackers", []) if t.get("status") == "ACTIVE"]
    if not active_trackers:
        return "You have no active flight price trackers running, sir."

    origin_clean = (origin or "").strip().lower()
    dest_clean = (destination or "").strip().lower()
    norm_origin_clean = _normalize_location(origin)[0].lower() if origin else ""
    norm_dest_clean = _normalize_location(destination)[0].lower() if destination else ""

    cancelled_routes = []
    for t in active_trackers:
        t_orig_raw = t.get("origin", "")
        t_dest_raw = t.get("destination", "")
        t_orig = t_orig_raw.lower()
        t_dest = t_dest_raw.lower()
        t_orig_norm = _normalize_location(t_orig_raw)[0].lower() if t_orig_raw else ""
        t_dest_norm = _normalize_location(t_dest_raw)[0].lower() if t_dest_raw else ""

        def _loc_matches(raw_q: str, norm_q: str, raw_t: str, norm_t: str) -> bool:
            return (
                (raw_q and (raw_q in raw_t or raw_q == norm_t))
                or (norm_q and (norm_q in raw_t or norm_q == norm_t))
            )

        match = False
        if not origin_clean and not dest_clean:
            match = True
        elif origin_clean and dest_clean:
            match = _loc_matches(origin_clean, norm_origin_clean, t_orig, t_orig_norm) and _loc_matches(
                dest_clean, norm_dest_clean, t_dest, t_dest_norm
            )
        elif origin_clean:
            match = _loc_matches(origin_clean, norm_origin_clean, t_orig, t_orig_norm)
        elif dest_clean:
            match = _loc_matches(dest_clean, norm_dest_clean, t_dest, t_dest_norm)

        if match:
            t["status"] = "CANCELLED"
            cancelled_routes.append(f"{t.get('origin')} to {t.get('destination')}")
            _delete_tracker_calendar_event(t)

    if cancelled_routes:
        _save_data(data)
        if len(cancelled_routes) == 1:
            return f"Stopped flight tracking for {cancelled_routes[0]}, sir."
        return f"Stopped tracking for {len(cancelled_routes)} flight routes ({', '.join(cancelled_routes)}), sir."

    return f"No active flight tracking found matching {origin} to {destination}, sir."


def sync_active_trackers_to_calendar() -> str:
    """Syncs the current best flight deals for all active trackers to Google Calendar."""
    active_ids = {t.get("id") for t in get_active_trackers()}
    if not active_ids:
        return "You have no active flight price trackers to sync to Google Calendar."

    data = _load_data()
    synced = []
    modified = False
    for t in data.get("trackers", []):
        if t.get("id") not in active_ids or t.get("status") != "ACTIVE":
            continue
        price = t.get("lowest_seen_price", t.get("baseline_price", 0))
        airline = t.get("best_airline", "Unknown")
        curr = t.get("currency", "CAD")
        prev_event_id = t.get("calendar_event_id")
        ok, _ = sync_price_drop_to_calendar(
            tracker=t,
            price=price,
            drop_amount=0,
            airline=airline,
            page_url=t.get("best_page_url"),
            flight_options=t.get("top_options"),
        )
        if t.get("calendar_event_id") != prev_event_id:
            modified = True
        if ok:
            synced.append(f"{t['origin']} → {t['destination']} (${price} {curr} on {airline})")

    if modified:
        _save_data(data)

    if synced:
        return f"Added low price flight deal notification to Google Calendar for: {', '.join(synced)}."
    return "Failed to sync flight deals to Google Calendar."
