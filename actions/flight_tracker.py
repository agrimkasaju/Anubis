# actions/flight_tracker.py

"""
Autonomous flight price tracking and polling engine for Anubis.
Monitors flight fares across exact dates or flexible month/date windows with exact
baggage allowance filters, running quiet headless checks during evening hours
(5:00 PM & 8:30 PM) and alerting on price drops.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

# Ensure project root in sys.path
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from actions.flight_finder import (
    _build_google_flights_url,
    _check_booking_horizon,
    _normalize_location,
    _parse_date,
    _parse_trip_days,
    _resolve_search_window,
    scan_flexible_range_headless,
    scrape_flights_headless,
)

TRACKERS_FILE = project_root / "data" / "flight_trackers.json"
TRACKERS_LOCK_FILE = project_root / "data" / ".flight_trackers.lock"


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
    with _trackers_file_lock(exclusive=True):
        TRACKERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = TRACKERS_FILE.with_suffix(".tmp")
        payload = json.dumps(data, indent=2)
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, TRACKERS_FILE)


def _price_to_int(price_val: str | int | float | None) -> int:
    digits = re.sub(r"[^\d]", "", str(price_val or ""))
    return int(digits) if digits else 999999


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

    bag_parts = []
    if tracker.get("carry_on", 0) > 0:
        bag_parts.append(f"{tracker['carry_on']} carry-on")
    if tracker.get("checked_bags", 0) > 0:
        bag_parts.append(f"{tracker['checked_bags']} checked bag(s)")
    bag_desc = f"Included Bags: {', '.join(bag_parts)}" if bag_parts else "Included Bags: Base fare (0 bags)"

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
        f"• Detected: {now.strftime('%A, %b %d at %I:%M %p')}",
    ]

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

    return cal_title, "\n".join(lines)


def sync_price_drop_to_calendar(
    tracker: dict,
    price: int,
    drop_amount: int = 0,
    airline: Optional[str] = None,
    page_url: Optional[str] = None,
    flight_options: Optional[list[dict]] = None,
    returning_options: Optional[list[dict]] = None,
) -> tuple[bool, str]:
    """Adds a Google Calendar notification event for a detected low price flight deal."""
    try:
        from actions.google_auth import get_calendar_service
        service = get_calendar_service(interactive=False)
        if not service:
            return False, "Google Calendar is not connected."

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

        origin = tracker.get("origin", "Origin")
        destination = tracker.get("destination", "Destination")

        cal_title, cal_desc = _format_calendar_details(
            tracker=tracker,
            price=price,
            drop_amount=drop_amount,
            airline=airline,
            page_url=page_url,
            flight_options=flight_options,
            returning_options=returning_options,
        )

        try:
            q_res = service.events().list(calendarId="primary", q=f"Flight Deal: {origin} → {destination}").execute()
            for old_item in q_res.get("items", []):
                service.events().delete(calendarId="primary", eventId=old_item["id"]).execute()
        except Exception:
            pass

        body = {
            "summary": cal_title,
            "description": cal_desc,
            "start": {"date": today_str},
            "end": {"date": tomorrow_str},
        }
        created = service.events().insert(calendarId="primary", body=body).execute()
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
) -> dict:
    """Creates and persists a new exact-date or flexible-range flight price tracker."""
    if not origin or not destination:
        return {"status": "error", "message": "Please provide both origin and destination to track flights."}

    norm_origin, _ = _normalize_location(origin)
    norm_dest, dest_note = _normalize_location(destination)
    curr = (currency or "CAD").strip().upper()

    is_flexible = bool(
        str(mode or "").strip().lower() == "flexible"
        or search_month
        or end_month
        or date_end
    )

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

        scan_res = scan_flexible_range_headless(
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
        )
        if not scan_res.get("durations"):
            return {
                "status": "error",
                "message": f"Could not find priced flights from {norm_origin} to {norm_dest} in {win_start} to {win_end}.",
            }

        dur_entry = scan_res["durations"][0]
        vb = dur_entry["verified_best"]
        dep_date = vb["date"]
        ret_date = vb.get("return_date")
        outbound = vb.get("outbound", [])
        returning = vb.get("returning", [])
        page_url = vb.get("page_url", "")
        baseline_price = vb["price_int"]
        best_airline = vb["airline"]
        price_band_low = dur_entry["price_min"]
        price_band_high = dur_entry["price_low_ceiling"]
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

        outbound, returning, page_url = scrape_flights_headless(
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

    now = datetime.now()
    data = _load_data()
    tracker_id = f"ft_{uuid.uuid4().hex[:8]}"
    tracker = {
        "id": tracker_id,
        "status": "ACTIVE",
        "mode": tracker_mode,
        "trip_type": eff_trip_type,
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
    }

    data["trackers"].append(tracker)
    _save_data(data)

    try:
        sync_price_drop_to_calendar(
            tracker=tracker,
            price=baseline_price,
            drop_amount=0,
            airline=best_airline,
            page_url=page_url,
            flight_options=outbound,
            returning_options=returning,
        )
    except Exception as ce:
        print(f"[FlightTracker] ⚠️ Calendar sync notice: {ce}")

    bag_str = ""
    if carry_on > 0 and checked_bags > 0:
        bag_str = f" with {carry_on} carry-on and {checked_bags} checked bag(s)"
    elif carry_on > 0:
        bag_str = f" with {carry_on} carry-on bag(s)"
    elif checked_bags > 0:
        bag_str = f" with {checked_bags} checked bag(s)"

    route_prefix = f"Using gateway {dest_note}. " if dest_note else ""
    if tracker_mode == "flexible":
        dur_desc = "one-way" if eff_trip_type == "one_way" else f"{chosen_trip_days}-day round-trip"
        best_span = f"{dep_date} to {ret_date}" if ret_date else dep_date
        msg = (
            f"{route_prefix}Tracking flexible {dur_desc} flights from {norm_origin} to {norm_dest} "
            f"between {win_start} and {win_end}{bag_str}. Current lowest price band is "
            f"${price_band_low}–${price_band_high} {curr}, with the best verified fare at "
            f"${baseline_price} {curr} ({best_span} on {best_airline}). "
            f"I'll poll at 5:00 PM and 8:30 PM until {expires_at[:10]} and alert you if prices drop."
        )
    else:
        trip_desc = f"{dep_date} to {ret_date}" if ret_date else f"{dep_date} (one-way)"
        msg = (
            f"{route_prefix}Tracking {eff_trip_type.replace('_', '-')} flights from {norm_origin} to {norm_dest} "
            f"({trip_desc}){bag_str}. Baseline price is ${baseline_price} {curr} on {best_airline}. "
            f"I'll poll at 5:00 PM and 8:30 PM until {expires_at[:10]} and alert you immediately if the price drops."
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


def poll_tracker(tracker: dict) -> Optional[dict]:
    """
    Executes a single headless scrape (exact or flexible) for a given tracker.
    Returns an alert dict if the price dropped below lowest_seen_price.
    """
    now = datetime.now()
    today_dt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    t_id = tracker["id"]
    tracker_mode = tracker.get("mode", "exact")
    eff_trip_type = tracker.get("trip_type") or ("round_trip" if tracker.get("return_date") else "one_way")
    curr = tracker.get("currency", "CAD")

    best_date = tracker.get("best_date") or tracker.get("date")
    best_ret_date = tracker.get("best_return_date") or tracker.get("return_date")
    price_band_low = tracker.get("price_band_low")
    price_band_high = tracker.get("price_band_high")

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

        scan_res = scan_flexible_range_headless(
            origin=tracker["origin"],
            destination=tracker["destination"],
            window_start=win_start_dt.strftime("%Y-%m-%d"),
            window_end=win_end_dt.strftime("%Y-%m-%d"),
            durations=[tracker.get("trip_days")],
            trip_type=eff_trip_type,
            passengers=tracker.get("passengers", 1),
            cabin=tracker.get("cabin", "economy"),
            carry_on=tracker.get("carry_on", 0),
            checked_bags=tracker.get("checked_bags", 0),
            airline=tracker.get("airline"),
            currency=curr,
        )
        if not scan_res.get("durations"):
            print(f"[FlightTracker] ⚠️ Flexible poll returned no priced dates for {t_id}")
            return None
        d_entry = scan_res["durations"][0]
        vb = d_entry["verified_best"]
        outbound = vb.get("outbound", [])
        returning = vb.get("returning", [])
        page_url = vb.get("page_url", "")
        current_price = vb["price_int"]
        current_airline = vb["airline"]
        best_date = vb["date"]
        best_ret_date = vb.get("return_date")
        price_band_low = d_entry["price_min"]
        price_band_high = d_entry["price_low_ceiling"]
    else:
        outbound, returning, page_url = scrape_flights_headless(
            origin=tracker["origin"],
            destination=tracker["destination"],
            date=tracker["date"],
            return_date=tracker.get("return_date"),
            passengers=tracker.get("passengers", 1),
            cabin=tracker.get("cabin", "economy"),
            carry_on=tracker.get("carry_on", 0),
            checked_bags=tracker.get("checked_bags", 0),
            airline=tracker.get("airline"),
            trip_type=eff_trip_type,
            currency=curr,
        )
        _, current_price, current_airline, _ = _select_best_candidate(
            outbound, returning, eff_trip_type, tracker.get("airline")
        )

    if current_price >= 999999:
        print(f"[FlightTracker] ⚠️ Could not extract valid price for tracker {t_id}")
        return None

    prev_lowest = tracker.get("lowest_seen_price", tracker.get("baseline_price", 999999))
    price_dropped = current_price < prev_lowest
    drop_amount = prev_lowest - current_price if price_dropped else 0

    data = _load_data()
    alert_info = None

    for t in data.get("trackers", []):
        if t["id"] == t_id:
            t["last_polled"] = now.isoformat()
            if outbound:
                t["top_options"] = outbound[:5]
            if page_url:
                t["best_page_url"] = page_url
            if tracker_mode == "flexible":
                t["date"] = best_date
                t["return_date"] = best_ret_date
                t["best_date"] = best_date
                t["best_return_date"] = best_ret_date
                t["price_band_low"] = price_band_low
                t["price_band_high"] = price_band_high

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

                bag_parts = []
                if t.get("carry_on", 0) > 0:
                    bag_parts.append(f"{t['carry_on']} carry-on")
                if t.get("checked_bags", 0) > 0:
                    bag_parts.append(f"{t['checked_bags']} checked bag(s)")
                bag_note = f" (includes {' and '.join(bag_parts)})" if bag_parts else ""
                date_note = f" for {best_date}" + (f" to {best_ret_date}" if best_ret_date else "")

                alert_title = f"✈️ Flight Price Drop: ${current_price} {curr}"
                alert_body = (
                    f"{t['origin']} → {t['destination']}{date_note} on {current_airline} dropped by ${drop_amount}!\n"
                    f"New price: ${current_price} {curr}{bag_note}."
                )
                spoken_alert = (
                    f"Flight price alert: Fares from {t['origin']} to {t['destination']}{date_note} "
                    f"dropped by ${drop_amount} down to ${current_price} {curr} on {current_airline}{bag_note}."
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
                    "spoken_alert": spoken_alert,
                }

            try:
                sync_price_drop_to_calendar(
                    tracker=t,
                    price=current_price,
                    drop_amount=drop_amount if price_dropped else 0,
                    airline=current_airline,
                    page_url=page_url,
                    flight_options=outbound,
                    returning_options=returning,
                )
            except Exception as ce:
                print(f"[FlightTracker] ⚠️ Calendar sync notice: {ce}")

            break

    _save_data(data)
    return alert_info


def poll_all_active_trackers() -> list[dict]:
    """Polls all active trackers and returns a list of price drop alerts."""
    active = get_active_trackers()
    if not active:
        return []

    print(f"[FlightTracker] ⏰ Polling {len(active)} active flight tracker(s)...")
    alerts = []
    for t in active:
        try:
            alert = poll_tracker(t)
            if alert:
                alerts.append(alert)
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
            try:
                from actions.google_auth import get_calendar_service
                service = get_calendar_service(interactive=False)
                if service:
                    q_res = service.events().list(calendarId="primary", q=f"Flight Deal: {t.get('origin')} → {t.get('destination')}").execute()
                    for old_item in q_res.get("items", []):
                        service.events().delete(calendarId="primary", eventId=old_item["id"]).execute()
            except Exception:
                pass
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
            lines.append(
                f"{i}. {t['origin']} to {t['destination']} ({dur_str}, window {t.get('window_start')} to {t.get('window_end')}){bag_str}. "
                f"Lowest seen: ${t.get('lowest_seen_price', t.get('baseline_price'))} {curr} on {t.get('best_airline')} ({best_span}). "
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

    origin_clean = origin.strip().lower()
    dest_clean = destination.strip().lower()
    norm_dest_clean = _normalize_location(destination)[0].lower() if destination else ""

    cancelled_routes = []
    for t in active_trackers:
        t_orig = t.get("origin", "").lower()
        t_dest = t.get("destination", "").lower()

        match = False
        if not origin_clean and not dest_clean:
            match = True
        elif origin_clean and dest_clean:
            match = origin_clean in t_orig and (dest_clean in t_dest or (norm_dest_clean and norm_dest_clean in t_dest))
        elif origin_clean:
            match = origin_clean in t_orig
        elif dest_clean:
            match = dest_clean in t_dest or (norm_dest_clean and norm_dest_clean in t_dest)

        if match:
            t["status"] = "CANCELLED"
            cancelled_routes.append(f"{t.get('origin')} to {t.get('destination')}")
            try:
                from actions.google_auth import get_calendar_service
                service = get_calendar_service(interactive=False)
                if service:
                    q_res = service.events().list(calendarId="primary", q=f"Flight Deal: {t.get('origin')} → {t.get('destination')}").execute()
                    for old_item in q_res.get("items", []):
                        service.events().delete(calendarId="primary", eventId=old_item["id"]).execute()
            except Exception:
                pass

    if cancelled_routes:
        _save_data(data)
        if len(cancelled_routes) == 1:
            return f"Stopped flight tracking for {cancelled_routes[0]}, sir."
        return f"Stopped tracking for {len(cancelled_routes)} flight routes ({', '.join(cancelled_routes)}), sir."

    return f"No active flight tracking found matching {origin} to {destination}, sir."


def sync_active_trackers_to_calendar() -> str:
    """Syncs the current best flight deals for all active trackers to Google Calendar."""
    active = get_active_trackers()
    if not active:
        return "You have no active flight price trackers to sync to Google Calendar."

    synced = []
    for t in active:
        price = t.get("lowest_seen_price", t.get("baseline_price", 0))
        airline = t.get("best_airline", "Unknown")
        curr = t.get("currency", "CAD")
        ok, _ = sync_price_drop_to_calendar(
            tracker=t,
            price=price,
            drop_amount=0,
            airline=airline,
            page_url=t.get("best_page_url"),
            flight_options=t.get("top_options"),
        )
        if ok:
            synced.append(f"{t['origin']} → {t['destination']} (${price} {curr} on {airline})")

    if synced:
        return f"Added low price flight deal notification to Google Calendar for: {', '.join(synced)}."
    return "Failed to sync flight deals to Google Calendar."
