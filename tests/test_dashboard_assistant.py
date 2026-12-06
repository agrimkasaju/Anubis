"""Tests for Orion Dashboard guided flight assistant, multi-turn follow-ups, and auth endpoints."""

from __future__ import annotations

import io
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

ANUBIS_DIR = Path(__file__).resolve().parent.parent
if str(ANUBIS_DIR) not in sys.path:
    sys.path.insert(0, str(ANUBIS_DIR))

import dashboard_assistant as da  # noqa: E402
import orion_dashboard  # noqa: E402


FIXED_TODAY = datetime(2026, 12, 3)


def _wait_for_task(task_id: str, timeout: float = 4.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = da.get_task_status(task_id)
        if t and t["status"] != "running":
            return t
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id} did not finish within {timeout}s")


def _sample_structured_flight(**overrides) -> dict:
    base = {
        "status": "ok",
        "mode": "range",
        "summary": (
            "For a 14-day round-trip flight from Ottawa to Dubai between 2026-12-03 and 2026-12-31, "
            "the best verified deal is $1707 CAD departing 2026-12-09 and returning 2026-12-23 on Qatar Airways."
        ),
        "route": {
            "origin": "Ottawa",
            "destination": "Dubai",
            "raw_origin": "Ottawa",
            "raw_destination": "Dubai",
            "route_note": None,
            "horizon_note": None,
        },
        "search_params": {
            "origin": "Ottawa",
            "destination": "Dubai",
            "mode": "range",
            "trip_type": "round_trip",
            "window_start": "2026-12-03",
            "window_end": "2026-12-31",
            "search_month": "December 2026",
            "trip_days": 14,
            "carry_on": 0,
            "checked_bags": 0,
            "currency": "CAD",
        },
        "price_band": {"min": 1707, "low_ceiling": 1950, "median": 1850, "max": 2400, "currency": "CAD"},
        "best_option": {
            "date": "2026-12-09",
            "return_date": "2026-12-23",
            "price": "$1707",
            "price_int": 1707,
            "airline": "Qatar Airways",
            "stops": 1,
            "duration": "17 hr 20 min",
            "separate_tickets": False,
            "page_url": "https://www.google.ca/travel/flights?q=ottawa+dubai",
        },
        "top_dates": [{"date": "2026-12-09", "return_date": "2026-12-23", "grid_price": 1707}],
        "top_options": [],
        "page_url": "https://www.google.ca/travel/flights?q=ottawa+dubai",
    }
    base.update(overrides)
    return base


def test_oneshot_ottawa_dubai_this_month_2_weeks_dispatches_and_returns_followups(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_oneshot")
    captured_params: list[dict] = []

    monkeypatch.setattr(
        da.client,
        "chat_json",
        lambda *a, **kw: {
            "intent": "flight_search",
            "slots": {
                "origin": "Ottawa",
                "destination": "Dubai",
                "search_month": "December 2026",
                "trip_type": "round_trip",
                "trip_days": 14,
            },
        },
    )

    def fake_search(params, on_progress=None, allow_open_browser=False):
        captured_params.append(params)
        if on_progress:
            on_progress("Scanning calendar prices...")
        return _sample_structured_flight()

    monkeypatch.setattr(da, "flight_finder_structured", fake_search)

    res = da.handle_chat(
        session_id="s_oneshot",
        message="find the cheapest trip from Ottawa to Dubai this month for 2 weeks",
        today=FIXED_TODAY,
    )
    assert res["status"] == "running"
    assert res["assistant_state"] == "searching"

    task = _wait_for_task(res["task_id"])
    assert task["status"] == "completed"
    payload = task["result"]
    assert payload["card"]["type"] == "flight_search"
    assert payload["card"]["data"]["best_option"]["price"] == "$1707"
    labels = [c["label"] for c in payload["followups"]]
    assert "Track this route" in labels
    assert "+1 Carry-on" in labels
    assert captured_params[0]["trip_days"] == 14
    assert captured_params[0]["origin"] == "Ottawa"
    assert captured_params[0]["destination"] == "Dubai"


def test_multiturn_guided_slot_filling_and_post_result_followups(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_guided")
    captured_search: list[dict] = []
    captured_track: list[dict] = []

    monkeypatch.setattr(da.client, "chat_json", lambda *a, **kw: {})
    monkeypatch.setattr(
        da,
        "flight_finder_structured",
        lambda params, on_progress=None, allow_open_browser=False: captured_search.append(params) or _sample_structured_flight(
            search_params={**params, "origin": params["origin"], "destination": params["destination"]}
        ),
    )
    monkeypatch.setattr(
        da,
        "add_flight_tracker",
        lambda **kw: captured_track.append(kw) or {"status": "success", "tracker": {"id": "ft_test123"}, "message": "Tracking Ottawa → Dubai."},
    )
    monkeypatch.setattr(
        da,
        "list_flight_trackers_structured",
        lambda include_expired=False: [{"id": "ft_test123", "status": "ACTIVE", "mode": "flexible", "trip_type": "round_trip", "origin": "Ottawa", "destination": "Dubai", "date": "2026-12-09", "baseline_price": 1707, "lowest_seen_price": 1707, "price_drop_total": 0, "currency": "CAD", "best_airline": "Qatar Airways", "carry_on": 1, "checked_bags": 0, "expires_at": "2026-12-17T23:59:59", "history_count": 1}],
    )

    # 1. Start guided flow -> asks route
    r1 = da.handle_chat("s_guided", action={"type": "start_flow", "payload": {"intent": "flight_search"}}, today=FIXED_TODAY)
    assert r1["assistant_state"] == "awaiting_followup"
    assert "route" in r1["message"].lower()

    # 2. User answers route -> asks travel window
    r2 = da.handle_chat("s_guided", message="Ottawa to Dubai", today=FIXED_TODAY)
    assert r2["assistant_state"] == "awaiting_followup"
    assert "when" in r2["message"].lower()

    # 3. User picks "This month" -> asks duration
    r3 = da.handle_chat("s_guided", message="this month", today=FIXED_TODAY)
    assert r3["assistant_state"] == "awaiting_followup"
    assert "one-way" in r3["message"].lower()

    # 4. User answers "2 weeks" -> runs async search
    r4 = da.handle_chat("s_guided", message="2 weeks", today=FIXED_TODAY)
    assert r4["status"] == "running"
    t4 = _wait_for_task(r4["task_id"])
    assert t4["result"]["card"]["type"] == "flight_search"

    # 5. Post-result follow-up: "add 1 carry-on"
    r5 = da.handle_chat("s_guided", message="add 1 carry-on", today=FIXED_TODAY)
    assert r5["status"] == "running"
    _wait_for_task(r5["task_id"])
    assert captured_search[-1]["carry_on"] == 1

    # 6. Post-result follow-up: "track this route" -> asks baggage/horizon quick-picks
    r6 = da.handle_chat("s_guided", message="track this route", today=FIXED_TODAY)
    assert r6["assistant_state"] == "awaiting_followup"
    chip_action = r6["followups"][1]["action"]

    # 7. User clicks "14 days · +1 Carry-on" chip -> adds tracker
    r7 = da.handle_chat("s_guided", action=chip_action, today=FIXED_TODAY)
    assert r7["status"] == "running"
    t7 = _wait_for_task(r7["task_id"])
    assert t7["result"]["card"]["type"] == "flight_trackers"
    assert captured_track[0]["origin"] == "Ottawa"
    assert captured_track[0]["destination"] == "Dubai"
    assert captured_track[0]["carry_on"] == 1


def test_regex_fallback_when_groq_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_fallback")
    monkeypatch.setattr(da.client, "chat_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Groq down")))
    monkeypatch.setattr(da, "flight_finder_structured", lambda params, **kw: _sample_structured_flight())

    res = da.handle_chat(
        "s_fallback",
        message="find the cheapest trip from Ottawa to Dubai this month for 2 weeks",
        today=FIXED_TODAY,
    )
    assert res["status"] == "running"
    task = _wait_for_task(res["task_id"])
    assert task["result"]["card"]["type"] == "flight_search"


def test_weather_and_cancel_flow(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_misc")
    monkeypatch.setattr(da, "fetch_live_weather", lambda city: f"Live Weather for {city}: Sunny +5C")

    w = da.handle_chat("s_misc", message="What's the weather in Ottawa?", today=FIXED_TODAY)
    assert w["status"] == "completed"
    assert "Ottawa" in w["message"]

    r1 = da.handle_chat("s_misc", action={"type": "start_flow", "payload": {"intent": "flight_search"}}, today=FIXED_TODAY)
    assert r1["assistant_state"] == "awaiting_followup"
    r2 = da.handle_chat("s_misc", message="cancel", today=FIXED_TODAY)
    assert r2["assistant_state"] == "idle"
    assert "cancelled" in r2["message"].lower()


def _invoke_handler(method: str, path: str, body: dict | None = None, authed: bool = True):
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    raw = json.dumps(body or {}).encode("utf-8") if body is not None else b""
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: authed

    captured: dict = {}

    def fake_send_json(payload, status=200):
        captured["status"] = status
        captured["payload"] = payload

    handler._send_json = fake_send_json
    if method == "GET":
        handler.do_GET()
    else:
        handler.do_POST()
    return captured["status"], captured["payload"]


def test_dashboard_assistant_and_tracker_endpoints_enforce_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orion_dashboard, "get_capabilities_payload", lambda: {"groups": [], "active_trackers_count": 0, "poll_status": {}})
    monkeypatch.setattr(orion_dashboard, "list_flight_trackers_structured", lambda include_expired=False: [])
    monkeypatch.setattr(orion_dashboard, "cancel_flight_tracker_by_id", lambda tid: {"ok": True, "tracker_id": tid, "message": f"Stopped {tid}"})
    monkeypatch.setattr(orion_dashboard, "handle_assistant_chat", lambda **kw: {"status": "completed", "assistant_state": "idle", "message": "ok"})
    monkeypatch.setattr(orion_dashboard, "start_poll_trackers_task", lambda **kw: {"status": "completed", "message": "No active trackers"})

    # Unauthenticated requests rejected with 401
    for method, path in [
        ("GET", "/api/assistant/capabilities"),
        ("GET", "/api/assistant/task?id=missing"),
        ("GET", "/api/flights/trackers"),
        ("POST", "/api/assistant/chat"),
        ("POST", "/api/assistant/reset"),
        ("POST", "/api/flights/trackers/cancel"),
        ("POST", "/api/flights/trackers/poll"),
    ]:
        status, _ = _invoke_handler(method, path, body={"message": "hi"}, authed=False)
        assert status == 401

    # Authenticated requests succeed
    s1, p1 = _invoke_handler("GET", "/api/assistant/capabilities", authed=True)
    assert s1 == 200 and "groups" in p1

    s2, p2 = _invoke_handler("GET", "/api/flights/trackers", authed=True)
    assert s2 == 200 and p2["trackers"] == []

    s3, p3 = _invoke_handler("POST", "/api/assistant/chat", body={"session_id": "t", "message": "help"}, authed=True)
    assert s3 == 200 and p3["message"] == "ok"

    s4, p4 = _invoke_handler("POST", "/api/flights/trackers/cancel", body={"tracker_id": "ft_123"}, authed=True)
    assert s4 == 200 and p4["ok"] is True

    s5, _ = _invoke_handler("POST", "/api/assistant/reset", body={"session_id": "t"}, authed=True)
    assert s5 == 200


def test_orion_dashboard_direct_web_tracker_and_flight_links(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_links")

    # 1. Direct web query returns web_links card with verified URLs and cleaned query
    captured_ddg: list[str] = []

    def fake_ddg(q: str, max_results: int = 5):
        captured_ddg.append(q)
        return [
            {
                "title": "CrowdStrike Security Advisory",
                "href": "https://www.crowdstrike.com/security-advisory/",
                "body": "Official remediation details and patch notes.",
            },
            {
                "title": "NVD — CVE Overview",
                "href": "https://nvd.nist.gov/vuln/detail/CVE-2026-0001",
                "body": "Severity and affected versions.",
            },
        ]

    monkeypatch.setattr(da.client, "chat_json", lambda *a, **kw: {"intent": "web_search", "slots": {"query": "CrowdStrike security advisory"}})
    monkeypatch.setattr(da.client, "chat", lambda *a, **kw: "Official advisory published by CrowdStrike.")
    monkeypatch.setattr(da, "_ddg_search", fake_ddg)

    r_web = da.handle_chat("s_links", message="direct me to the CrowdStrike security advisory", today=FIXED_TODAY)
    assert r_web["status"] == "completed"
    assert captured_ddg[-1] == "CrowdStrike security advisory"
    assert r_web["card"]["type"] == "web_links"
    assert r_web["card"]["primary_label"] == "Direct Link"
    assert r_web["card"]["links"][0]["url"] == "https://www.crowdstrike.com/security-advisory/"

    # 2. Flight tracker link request returns flight_trackers card with fallback best_page_url
    from actions import flight_tracker as ft

    monkeypatch.setattr(
        ft,
        "_load_data",
        lambda: {
            "trackers": [
                {
                    "id": "ft_calgary",
                    "status": "ACTIVE",
                    "mode": "exact",
                    "trip_type": "round_trip",
                    "origin": "Ottawa",
                    "destination": "Calgary",
                    "date": "2026-12-19",
                    "return_date": "2027-01-03",
                    "baseline_price": 851,
                    "lowest_seen_price": 686,
                    "currency": "CAD",
                    "best_airline": "Air Canada",
                    "best_page_url": None,
                    "created_at": "2026-12-01T10:00:00",
                    "expires_at": "2026-12-30T23:59:59",
                    "history": [],
                }
            ]
        },
    )
    monkeypatch.setattr(ft, "get_active_trackers", lambda: [])

    r_trk = da.handle_chat("s_links", message="give me the link for my Ottawa to Calgary flight tracker", today=FIXED_TODAY)
    assert r_trk["status"] == "completed"
    assert r_trk["card"]["type"] == "flight_trackers"
    trk_url = r_trk["card"]["trackers"][0]["best_page_url"]
    assert trk_url.startswith("https://www.google.ca/travel/flights")
    assert trk_url in r_trk["message"]

    # 3. Direct flight link for explicit route + date returns instant Google Flights web_links card
    r_flt = da.handle_chat("s_links", message="give me a link to flights from Ottawa to Tokyo on May 10", today=FIXED_TODAY)
    assert r_flt["status"] == "completed"
    assert r_flt["card"]["type"] == "web_links"
    assert r_flt["card"]["links"][0]["url"].startswith("https://www.google.ca/travel/flights")
    assert any(chip["label"] == "Run live fare scan" for chip in r_flt["followups"])
