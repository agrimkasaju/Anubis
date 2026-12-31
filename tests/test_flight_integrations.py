"""End-to-end integration tests for SerpApi flights, discounts, trackers, calendar sync, and dashboard HTTP."""

from __future__ import annotations

import io
import json
import os
import sys
import time
import types
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import config as app_config
import dashboard_assistant as da
import orion_dashboard
from actions import flight_finder as ff
from actions import flight_providers as fp
from actions import flight_tracker as ft
from memory.config_manager import get_serpapi_key
from services import flight_poller as poller


def _wait_for_task(task_id: str, timeout: float = 4.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        t = da.get_task_status(task_id)
        if t and t["status"] != "running":
            return t
        time.sleep(0.02)
    raise AssertionError(f"Task {task_id} did not finish within {timeout}s")


def _invoke_dashboard(method: str, path: str, body: dict | None = None, authed: bool = True):
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    raw = json.dumps(body or {}).encode("utf-8") if body is not None else b""
    handler.path = path
    handler.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"}
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: authed

    captured: dict[str, Any] = {}

    def fake_send_json(payload, status=200):
        captured["status"] = status
        captured["payload"] = payload

    handler._send_json = fake_send_json
    if method == "GET":
        handler.do_GET()
    else:
        handler.do_POST()
    return captured["status"], captured["payload"]


def _isolate_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ff, "LAST_SEARCH_CACHE_PATH", tmp_path / "last_flight_search.json")
    monkeypatch.setattr(ft, "TRACKERS_FILE", tmp_path / "flight_trackers.json")
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", tmp_path / ".flight_trackers.lock")
    monkeypatch.setattr(poller, "POLL_STATE_FILE", tmp_path / "flight_poll_state.json")
    monkeypatch.setattr(poller, "POLL_STATE_LOCK_FILE", tmp_path / ".flight_poll_state.lock")
    monkeypatch.setattr(da, "POLL_STATE_FILE", tmp_path / "flight_poll_state.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_PATH", tmp_path / "flight_api_quota.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_LOCK_PATH", tmp_path / ".flight_api_quota.lock")
    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_PATH", tmp_path / "travel_prefs.json")
    monkeypatch.setattr(app_config, "_TRAVEL_PREFS_LOCK_PATH", tmp_path / ".travel_prefs.lock")
    monkeypatch.setattr(ft, "_send_desktop_notification", lambda title, body: None)


def _sample_qatar_flight(price: int = 1480, departure_token: str | None = "tok_qr_1") -> dict[str, Any]:
    return {
        "price": price,
        "total_duration": 1410,
        "departure_token": departure_token,
        "flights": [
            {
                "airline": "Qatar Airways",
                "departure_airport": {"id": "YYC", "time": "2027-09-01 17:45"},
                "arrival_airport": {"id": "DOH", "time": "2027-09-02 18:10"},
                "duration": 805,
            },
            {
                "airline": "Qatar Airways",
                "departure_airport": {"id": "DOH", "time": "2027-09-02 21:00"},
                "arrival_airport": {"id": "KTM", "time": "2027-09-03 04:30"},
                "duration": 270,
            },
        ],
        "extensions": ["1 carry-on bag included"],
    }


def test_e2e_flight_search_serpapi_discounts_and_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_state(tmp_path, monkeypatch)
    monkeypatch.setenv("SERPAPI_API_KEY", "test-serpapi-key-xyz")
    monkeypatch.setattr(ff, "get_serpapi_key", lambda: "test-serpapi-key-xyz")

    app_config.save_travel_prefs(student=True, card_programs=["aeroplan"], show_web_coupon_links=True)

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.url.params.get("departure_token"):
            return httpx.Response(
                200,
                json={"best_flights": [_sample_qatar_flight(price=1480, departure_token=None)]},
            )
        return httpx.Response(
            200,
            json={
                "best_flights": [_sample_qatar_flight(price=1480, departure_token="tok_qr_1")],
                "search_metadata": {
                    "google_flights_url": "https://www.google.com/travel/flights?tfs=yyc_ktm_exact"
                },
            },
        )

    transport = httpx.MockTransport(handler)
    orig_cls = fp.SerpApiFlightProvider
    monkeypatch.setattr(
        ff,
        "SerpApiFlightProvider",
        lambda api_key, **kw: orig_cls(api_key, transport=transport, **kw),
    )

    structured = ff.flight_finder_structured(
        {
            "origin": "Calgary",
            "destination": "Nepal",
            "date": "2027-09-01",
            "return_date": "2027-09-15",
            "carry_on": 1,
            "checked_bags": 1,
        },
        allow_open_browser=False,
    )
    assert structured["status"] == "ok"
    assert structured["provider"] == "serpapi"
    assert structured["route"]["origin"] == "YYC"
    assert structured["route"]["destination"] == "KTM"
    assert structured["route"]["baggage_note"] is not None
    assert "checked-bag" in structured["route"]["baggage_note"].lower()
    assert any(d["program_name"] == "Qatar Airways Student Club" for d in structured["discounts"])
    assert seen_requests[0].url.params["departure_id"] == "YYC"
    assert seen_requests[0].url.params["arrival_id"] == "KTM"

    spoken = ff.flight_finder(
        {
            "origin": "Calgary",
            "destination": "Nepal",
            "date": "2027-09-01",
            "return_date": "2027-09-15",
            "carry_on": 1,
            "checked_bags": 1,
        }
    )
    assert "Qatar Airways Student Club" in spoken
    assert "checked-bag" in spoken.lower()

    cached = json.loads((tmp_path / "last_flight_search.json").read_text(encoding="utf-8"))
    assert cached["latest"]["provider"] == "serpapi"
    assert cached["latest"]["baggage_note"] is not None
    assert any(d["program_name"] == "Qatar Airways Student Club" for d in cached["latest"]["discounts"])


def test_e2e_tracker_poller_quota_and_idempotent_calendar_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_state(tmp_path, monkeypatch)
    monkeypatch.setenv("SERPAPI_API_KEY", "test-serpapi-key-xyz")
    monkeypatch.setenv("SERPAPI_MONTHLY_LIMIT", "10")
    monkeypatch.setenv("SERPAPI_POLL_BUDGET_LIMIT", "2")
    monkeypatch.setattr(ff, "get_serpapi_key", lambda: "test-serpapi-key-xyz")
    monkeypatch.setattr(ft, "get_serpapi_key", lambda: "test-serpapi-key-xyz")

    poll_phase = {"step": "baseline"}

    def handler(request: httpx.Request) -> httpx.Response:
        engine = request.url.params.get("engine")
        if engine == "google_flights_calendar":
            price = 1520 if poll_phase["step"] in ("baseline", "routine") else 1340
            return httpx.Response(
                200,
                json={
                    "calendar": [
                        {"departure": "2027-09-05", "price": price},
                        {"departure": "2027-09-14", "price": price + 40},
                        {"departure": "2027-09-24", "price": price + 80},
                    ]
                },
            )
        raise AssertionError(f"Unexpected non-calendar engine call during flexible tracker test: {engine}")

    transport = httpx.MockTransport(handler)
    orig_cls = fp.SerpApiFlightProvider
    monkeypatch.setattr(
        ff,
        "SerpApiFlightProvider",
        lambda api_key, **kw: orig_cls(api_key, transport=transport, **kw),
    )

    # Fake Google Calendar service capturing insert vs patch + calendarId
    cal_calls: list[dict[str, Any]] = []
    cal_enabled = {"ok": True}

    class _FakeEvents:
        def insert(self, calendarId: str, body: dict):
            cal_calls.append({"op": "insert", "calendarId": calendarId, "body": body})
            return types.SimpleNamespace(
                execute=lambda: {"id": "evt_123", "htmlLink": "https://calendar.google.com/event?eid=evt_123"}
            )

        def patch(self, calendarId: str, eventId: str, body: dict):
            cal_calls.append({"op": "patch", "calendarId": calendarId, "eventId": eventId, "body": body})
            return types.SimpleNamespace(
                execute=lambda: {"id": eventId, "htmlLink": f"https://calendar.google.com/event?eid={eventId}"}
            )

    fake_google_auth = types.ModuleType("actions.google_auth")
    fake_google_auth.get_calendar_service = lambda interactive=False: (
        types.SimpleNamespace(events=lambda: _FakeEvents()) if cal_enabled["ok"] else None
    )
    fake_google_auth.get_service_account_credentials = lambda: object()
    fake_google_auth.get_target_calendar_id = lambda: "anubis-flights@group.calendar.google.com"
    monkeypatch.setitem(sys.modules, "actions.google_auth", fake_google_auth)

    # 1. Create flexible tracker (single google_flights_calendar query -> 1 interactive credit)
    created = ft.add_flight_tracker(
        origin="Calgary",
        destination="Nepal",
        mode="flexible",
        search_month="September 2027",
        trip_days=14,
        carry_on=1,
        checked_bags=1,
    )
    assert created["status"] == "success"
    assert fp.get_flight_quota_status()["interactive_used"] == 1
    trk = created["tracker"]
    assert trk["origin"] == "YYC"
    assert trk["destination"] == "KTM"
    assert len(trk["price_ranges"]) == 3
    assert trk["calendar_event_id"] == "evt_123"
    assert cal_calls[0]["op"] == "insert"
    assert cal_calls[0]["calendarId"] == "anubis-flights@group.calendar.google.com"
    desc0 = cal_calls[0]["body"]["description"]
    assert len(desc0) <= 4000
    assert "<" not in desc0 and ">" not in desc0
    assert "checked bag(s)" not in desc0
    assert "Baggage Note:" in desc0

    # 2. Routine poll (no drop): 1 poll credit, updates price_ranges, patches same event
    poll_phase["step"] = "routine"
    alert_none = ft.poll_tracker(ft.get_active_trackers()[0], is_poll=True)
    assert alert_none is None
    assert fp.get_flight_quota_status()["poll_used"] == 1
    persisted_after_routine = ft.get_active_trackers()[0]
    assert persisted_after_routine["best_airline"] == "Available airline"
    assert len(persisted_after_routine["price_ranges"]) == 3
    assert cal_calls[-1]["op"] == "patch"
    assert cal_calls[-1]["eventId"] == "evt_123"

    # 3. Price-drop poll: strictly 1 poll credit (calendar only, no secondary exact search), updates price & patches same event
    poll_phase["step"] = "drop"
    alert_drop = ft.poll_tracker(ft.get_active_trackers()[0], is_poll=True)
    assert alert_drop is not None
    assert alert_drop["new_price"] == 1340
    assert alert_drop["drop_amount"] == 180
    assert len(alert_drop["price_ranges"]) == 3
    assert fp.get_flight_quota_status()["poll_used"] == 2
    assert cal_calls[-1]["op"] == "patch"
    assert cal_calls[-1]["eventId"] == "evt_123"

    # format_poll_alert_summary avoids duplicating the 3-range sentence already in spoken_alert
    formatted_alert = poller.format_poll_alert_summary(alert_drop)
    assert formatted_alert.count("Price ranges:") == 1

    # 4. Missing OAuth token returns graceful (False, message)
    cal_enabled["ok"] = False
    ok_cal, cal_msg = ft.sync_price_drop_to_calendar(ft.get_active_trackers()[0], price=1340)
    assert ok_cal is False
    assert "not connected" in cal_msg.lower()

    # 5. Poll budget exhausted (2/2): next poll raises FlightQuotaExceededError & poller pauses
    with pytest.raises(fp.FlightQuotaExceededError):
        ft.poll_tracker(ft.get_active_trackers()[0], is_poll=True)
    should_run, skip_reason = poller._should_run_slot("17:00", 1, poller._default_poll_state(), datetime(2027, 9, 1, 17, 5))
    assert should_run is False
    assert "poll budget" in (skip_reason or "").lower()


def test_e2e_dashboard_http_auth_quota_and_zero_credit_student_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_state(tmp_path, monkeypatch)
    monkeypatch.setenv("SERPAPI_API_KEY", "test-serpapi-key-xyz")
    monkeypatch.setattr(ff, "get_serpapi_key", lambda: "test-serpapi-key-xyz")
    monkeypatch.setattr(da.noiro_client, "check_health", lambda timeout=1.0: {"online": False})

    serpapi_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        serpapi_calls["count"] += 1
        return httpx.Response(
            200,
            json={
                "best_flights": [_sample_qatar_flight(price=1490, departure_token=None)],
                "search_metadata": {"google_flights_url": "https://www.google.com/travel/flights?tfs=dash"},
            },
        )

    transport = httpx.MockTransport(handler)
    orig_cls = fp.SerpApiFlightProvider
    monkeypatch.setattr(
        ff,
        "SerpApiFlightProvider",
        lambda api_key, **kw: orig_cls(api_key, transport=transport, **kw),
    )

    monkeypatch.setattr(
        da.client,
        "chat_json",
        lambda *a, **kw: {
            "intent": "flight_search",
            "slots": {
                "origin": "Calgary",
                "destination": "Nepal",
                "date": "2027-09-01",
                "trip_type": "one_way",
            },
        },
    )

    # 1. Auth enforcement: 401 when unauthenticated
    s_unauth, _ = _invoke_dashboard("GET", "/api/assistant/capabilities", authed=False)
    assert s_unauth == 401
    s_unauth_chat, _ = _invoke_dashboard("POST", "/api/assistant/chat", body={"message": "hi"}, authed=False)
    assert s_unauth_chat == 401

    # 2. Capabilities exposes poll_status.quota
    s_cap, p_cap = _invoke_dashboard("GET", "/api/assistant/capabilities", authed=True)
    assert s_cap == 200
    assert "quota" in p_cap["poll_status"]
    assert p_cap["poll_status"]["quota"]["monthly_limit"] == 250
    assert p_cap["poll_status"]["quota"]["poll_budget_limit"] == 150

    # 3. Chat flight search -> flight_search card with discounts[] + "Check student discounts" chip
    da.reset_session("s_e2e_dash")
    s_chat, p_chat = _invoke_dashboard(
        "POST",
        "/api/assistant/chat",
        body={"session_id": "s_e2e_dash", "message": "find one-way flights from Calgary to Nepal on 2027-09-01"},
        authed=True,
    )
    assert s_chat == 200
    assert p_chat["status"] == "running"

    task = _wait_for_task(p_chat["task_id"])
    assert task["status"] == "completed"
    res = task["result"]
    assert res["card"]["type"] == "flight_search"
    assert any(d["program_name"] == "Qatar Airways Student Club" for d in res["card"]["data"]["discounts"])
    student_chip = next((c for c in res["followups"] if c["label"] == "Check student discounts"), None)
    assert student_chip is not None

    calls_before_chip = serpapi_calls["count"]
    assert calls_before_chip == 1

    # 4. Zero-credit check_student_discounts action makes 0 SerpApi calls
    s_disc, p_disc = _invoke_dashboard(
        "POST",
        "/api/assistant/chat",
        body={"session_id": "s_e2e_dash", "action": student_chip["action"]},
        authed=True,
    )
    assert s_disc == 200
    assert p_disc["status"] == "completed"
    assert serpapi_calls["count"] == calls_before_chip
    assert "Qatar Airways Student Club" in p_disc["message"]


def test_backward_compat_legacy_trackers_and_search_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_state(tmp_path, monkeypatch)

    future_dep = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    future_exp = (datetime.now() + timedelta(days=40)).strftime("%Y-%m-%dT23:59:59")

    # Legacy flight_trackers.json (city names, no provider/baggage_note/calendar_event_id/mode/trip_type)
    (tmp_path / "flight_trackers.json").write_text(
        json.dumps({
            "trackers": [
                {
                    "id": "ft_legacy_yyc",
                    "status": "ACTIVE",
                    "created_at": "2026-12-01T10:00:00",
                    "expires_at": future_exp,
                    "origin": "Calgary",
                    "destination": "Nepal",
                    "date": future_dep,
                    "return_date": None,
                    "baseline_price": 1600,
                    "lowest_seen_price": 1600,
                    "currency": "CAD",
                    "best_airline": "Qatar Airways",
                    "history": [],
                }
            ]
        }),
        encoding="utf-8",
    )

    # Legacy last_flight_search.json (missing provider/baggage_note/discounts)
    (tmp_path / "last_flight_search.json").write_text(
        json.dumps({
            "latest": {
                "origin": "Calgary",
                "destination": "Nepal",
                "date": future_dep,
                "return_date": None,
                "trip_type": "one_way",
                "price": "$1550",
                "currency": "CAD",
                "airline": "Qatar Airways",
                "page_url": "https://www.google.ca/travel/flights?q=One+way+flights+from+YYC+to+KTM",
            }
        }),
        encoding="utf-8",
    )

    listed = ft.list_flight_trackers_structured()
    assert len(listed) == 1
    assert listed[0]["id"] == "ft_legacy_yyc"
    assert listed[0]["provider"] is None
    assert listed[0]["baggage_note"] is None

    polled_routes: list[tuple[str, str]] = []

    def fake_search(**kw):
        polled_routes.append((kw["origin"], kw["destination"]))
        return (
            [{"airline": "Qatar Airways", "price": "$1490", "stops": 1}],
            [],
            "https://www.google.ca/travel/flights?q=legacy",
            None,
        )

    monkeypatch.setattr(ft, "search_flights", fake_search)
    monkeypatch.setattr(ft, "sync_price_drop_to_calendar", lambda **kw: (True, ""))
    alert = ft.poll_tracker(ft.get_active_trackers()[0])
    assert polled_routes == [("YYC", "KTM")]
    assert alert is not None and alert["new_price"] == 1490

    cancel_msg = ft.cancel_flight_tracker(origin="YYC", destination="KTM")
    assert "Stopped flight tracking" in cancel_msg
    assert ft.list_flight_trackers_structured() == []

    # Legacy search cache still works with open_browser / show_last_search
    cached_res = ff.flight_finder_structured({"mode": "open_browser"}, allow_open_browser=False)
    assert cached_res["status"] == "cached"
    assert cached_res["best_option"]["price"] == "$1550"
    assert any(d["program_name"] == "Qatar Airways Student Club" for d in cached_res["discounts"])


@pytest.mark.live_serpapi
@pytest.mark.skipif(os.getenv("RUN_LIVE_SERPAPI") != "1", reason="Opt-in live SerpApi smoke test")
def test_live_serpapi_smoke_yyc_ktm(tmp_path: Path) -> None:
    api_key = get_serpapi_key()
    if not api_key:
        pytest.skip("SERPAPI_API_KEY not configured")

    ledger = fp.FlightQuotaLedger(
        quota_path=tmp_path / "live_quota.json",
        lock_path=tmp_path / ".live_quota.lock",
        monthly_limit=2,
        poll_budget_limit=0,
    )
    with fp.SerpApiFlightProvider(api_key, ledger=ledger) as prov:
        out, ret, page_url, _ = prov.search_exact(
            origin="YYC",
            destination="KTM",
            date="2027-09-01",
            return_date="2027-09-15",
            trip_type="round_trip",
            currency="CAD",
            fetch_return_legs=False,
        )
        assert page_url.startswith("https://")
        assert isinstance(out, list) and isinstance(ret, list)

        cal = prov.scan_range(
            origin="YYC",
            destination="KTM",
            window_start="2027-09-01",
            window_end="2027-09-30",
            durations=[14],
            trip_type="round_trip",
            currency="CAD",
            verify_best=False,
        )
        assert cal["status"] == "success"
        assert cal["durations"]
        fares = cal["durations"][0]["daily_fares"]
        assert len(fares) > 0
        assert all("2027-09-01" <= d <= "2027-09-30" for d in fares)
        assert ledger.get_status()["used"] <= 2
