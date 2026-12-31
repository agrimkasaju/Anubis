# services/flight_poller.py

"""
Background flight price polling daemon for Anubis.
Runs continuously inside the Anubis background service.
Customized for evening availability (5:00 PM to 9:30 PM):
  - Primary poll: 5:00 PM (17:00) with automatic catch-up if computer turns on past 5:00 PM.
  - Secondary poll: 8:30 PM (20:30) for evening airline fare updates before going offline at 9:30 PM.
  - Persists polling state so restarts or wakeups never duplicate or miss checks.
"""

import asyncio
import calendar
from datetime import datetime
import json
from pathlib import Path
import sys

# Ensure project root in sys.path
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from actions.flight_providers import (
    can_spend_poll_quota,
    get_flight_quota_status,
    write_json_atomic,
)
from actions.flight_discounts import format_discounts_spoken
from actions.flight_tracker import (
    _format_price_ranges_summary,
    get_active_trackers,
    poll_all_active_trackers,
)

POLL_STATE_FILE = project_root / "data" / "flight_poll_state.json"
POLL_STATE_LOCK_FILE = project_root / "data" / ".flight_poll_state.lock"
QUOTA_RECHECK_DEBOUNCE_SECONDS = 3600


def _default_poll_state(date_str: str = "", last_poll_timestamp: str | None = None) -> dict:
    return {
        "date": date_str,
        "completed_slots": [],
        "last_poll_timestamp": last_poll_timestamp,
        "quota_paused": False,
        "quota_pause_reason": None,
        "last_quota_check": None,
    }


def _load_poll_state() -> dict:
    POLL_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if POLL_STATE_FILE.exists():
        try:
            raw = json.loads(POLL_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = _default_poll_state()
                state.update(raw)
                if not isinstance(state.get("completed_slots"), list):
                    state["completed_slots"] = []
                state["quota_paused"] = bool(state.get("quota_paused", False))
                return state
        except Exception:
            pass
    return _default_poll_state()


def _save_poll_state(state: dict):
    try:
        write_json_atomic(POLL_STATE_FILE, state, lock_path=POLL_STATE_LOCK_FILE)
    except Exception as e:
        print(f"[FlightPoller] ⚠️ Error saving poll state: {e}")


def _should_run_slot(
    slot_str: str,
    active_count: int,
    state: dict,
    now: datetime,
) -> tuple[bool, str | None]:
    """Evaluates quota and auto-throttling rules for a scheduled poll slot."""
    if active_count <= 0:
        return True, None

    allowed, reason = can_spend_poll_quota(active_count)
    if not allowed:
        return False, reason or "Monthly SerpApi background poll budget exhausted"

    if slot_str == "20:30":
        days_in_month = calendar.monthrange(now.year, now.month)[1]
        remaining_days_in_month = max(1, days_in_month - now.day + 1)
        remaining_slots = max(1, remaining_days_in_month * 2 - 1)
        quota_status = get_flight_quota_status()
        poll_remaining = int(quota_status.get("poll_remaining", 0))
        raw_remaining = quota_status.get("remaining")
        total_remaining = int(raw_remaining) if raw_remaining is not None else poll_remaining
        effective_remaining = min(poll_remaining, total_remaining)
        needed_for_both_slots = active_count * remaining_slots
        if effective_remaining < needed_for_both_slots:
            return (
                False,
                f"Auto-throttled secondary 20:30 slot (effective_remaining={effective_remaining} < {needed_for_both_slots})",
            )

    return True, None


def format_poll_alert_summary(alert: dict) -> str:
    """Formats a poll alert with optional 3-range breakdown and verified discounts."""
    if not isinstance(alert, dict):
        return ""
    base = str(alert.get("spoken_alert") or "").strip()
    base_lower = base.lower()
    extras: list[str] = []
    price_ranges = alert.get("price_ranges")
    if isinstance(price_ranges, list) and price_ranges:
        curr = str(alert.get("currency") or "CAD")
        pref = alert.get("preferred_window")
        ranges_txt = _format_price_ranges_summary(price_ranges, currency=curr, preferred_window=pref)
        if ranges_txt and ranges_txt.lower() not in base_lower and "price ranges:" not in base_lower:
            extras.append(f"Price ranges: {ranges_txt}.")
    discounts = alert.get("discounts")
    if isinstance(discounts, list) and discounts:
        disc_txt = format_discounts_spoken(discounts, max_items=1)
        if disc_txt and disc_txt.lower() not in base_lower:
            extras.append(disc_txt)
    if not extras:
        return base
    return " ".join(part for part in (base, *extras) if part)


class FlightPollerDaemon:
    def __init__(self, speech_callback=None):
        self.speech_callback = speech_callback
        self._running = False

    async def start(self):
        if self._running:
            return
        self._running = True
        print("[FlightPoller] 🛫 Daemon started (Evening window: 5:00 PM to 9:30 PM with wake catch-up).")

        try:
            while self._running:
                try:
                    now = datetime.now()
                    today_str = now.strftime("%Y-%m-%d")

                    state = _load_poll_state()
                    if state.get("date") != today_str:
                        state = _default_poll_state(
                            date_str=today_str,
                            last_poll_timestamp=state.get("last_poll_timestamp"),
                        )
                        _save_poll_state(state)

                    # Evaluate if a poll is due
                    slot_to_run = None
                    poll_reason = None

                    # Check minimum interval debounce (at least 45 minutes between polls)
                    last_ts = state.get("last_poll_timestamp")
                    mins_since_last = 999999
                    if last_ts:
                        try:
                            mins_since_last = (now - datetime.fromisoformat(last_ts)).total_seconds() / 60
                        except Exception:
                            pass

                    # Check Slot 1: 5:00 PM (17:00) onwards
                    if "17:00" not in state["completed_slots"] and now.hour >= 17:
                        if mins_since_last >= 45:
                            slot_to_run = "17:00"
                            if now.hour == 17 and now.minute < 10:
                                poll_reason = "5:00 PM scheduled evening poll"
                            else:
                                poll_reason = f"Missed 5:00 PM catch-up poll (computer online at {now.strftime('%I:%M %p')})"

                    # Check Slot 2: 8:30 PM (20:30) onwards (before 9:30 PM)
                    elif "20:30" not in state["completed_slots"] and (now.hour > 20 or (now.hour == 20 and now.minute >= 30)):
                        if mins_since_last >= 45:
                            slot_to_run = "20:30"
                            poll_reason = f"8:30 PM evening fare update poll (at {now.strftime('%I:%M %p')})"

                    if slot_to_run:
                        active = get_active_trackers()
                        if active:
                            # Debounce quota re-checks while paused (at most once per hour)
                            skip_for_debounce = False
                            if state.get("quota_paused") and state.get("last_quota_check"):
                                try:
                                    secs_since_check = (
                                        now - datetime.fromisoformat(state["last_quota_check"])
                                    ).total_seconds()
                                    if secs_since_check < QUOTA_RECHECK_DEBOUNCE_SECONDS:
                                        skip_for_debounce = True
                                except Exception:
                                    pass

                            if skip_for_debounce:
                                await asyncio.sleep(30)
                                continue

                            should_run, skip_reason = _should_run_slot(slot_to_run, len(active), state, now)
                            if not should_run:
                                if skip_reason and skip_reason.startswith("Auto-throttled"):
                                    print(f"[FlightPoller] ⏸️ {skip_reason}; keeping 17:00 primary slot active.")
                                    if slot_to_run not in state["completed_slots"]:
                                        state["completed_slots"].append(slot_to_run)
                                    _save_poll_state(state)
                                else:
                                    state["quota_paused"] = True
                                    state["quota_pause_reason"] = skip_reason
                                    state["last_quota_check"] = now.isoformat()
                                    print(f"[FlightPoller] ⏸️ Pausing background flight polls: {skip_reason}")
                                    _save_poll_state(state)
                                await asyncio.sleep(30)
                                continue

                            # Quota available again: clear any stale pause flags
                            state["quota_paused"] = False
                            state["quota_pause_reason"] = None
                            state["last_quota_check"] = None

                            print(f"[FlightPoller] ⏰ {poll_reason} for {len(active)} active tracker(s)...")
                            loop = asyncio.get_running_loop()
                            alerts = await loop.run_in_executor(None, poll_all_active_trackers)

                            if alerts and self.speech_callback:
                                for alert in alerts:
                                    try:
                                        self.speech_callback(format_poll_alert_summary(alert))
                                    except Exception as se:
                                        print(f"[FlightPoller] ⚠️ Speech alert failed: {se}")

                            post_allowed, post_reason = can_spend_poll_quota(1)
                            if not post_allowed:
                                state["quota_paused"] = True
                                state["quota_pause_reason"] = post_reason
                                state["last_quota_check"] = now.isoformat()

                            # Mark slot completed
                            if slot_to_run not in state["completed_slots"]:
                                state["completed_slots"].append(slot_to_run)
                            state["last_poll_timestamp"] = now.isoformat()
                            # If computer first came online late (after 20:30), mark both slots completed
                            if now.hour > 20 or (now.hour == 20 and now.minute >= 30):
                                if "17:00" not in state["completed_slots"]:
                                    state["completed_slots"].append("17:00")
                                if "20:30" not in state["completed_slots"]:
                                    state["completed_slots"].append("20:30")
                            _save_poll_state(state)

                    await asyncio.sleep(30)

                except asyncio.CancelledError:
                    break
                except Exception as e:
                    print(f"[FlightPoller] ⚠️ Daemon loop error: {e}")
                    await asyncio.sleep(60)
        finally:
            self._running = False
            print("[FlightPoller] 🛑 Daemon stopped.")

    def stop(self):
        self._running = False
        print("[FlightPoller] 🛑 Daemon stopped.")


_daemon: FlightPollerDaemon | None = None


def get_poller_daemon(speech_callback=None) -> FlightPollerDaemon:
    global _daemon
    if _daemon is None:
        _daemon = FlightPollerDaemon(speech_callback=speech_callback)
    elif speech_callback and not _daemon.speech_callback:
        _daemon.speech_callback = speech_callback
    return _daemon
