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


def _sample_stock_payload(ticker: str = "NVDA") -> dict:
    return {
        "ticker": ticker,
        "current_price": 142.07,
        "two_week_low": 118.25,
        "two_week_high": 145.93,
        "macro_regime": "Death Cross (50 < 200)",
        "rsi_14": 47.6,
        "drawdown_2w_pct": -2.6,
        "exhaustion_label": "NORMAL_DISTRIBUTION",
        "is_dip_regime": True,
        "price_regime": "NEUTRAL_CONSOLIDATION",
        "portfolio_action": "HOLD_TRAIL",
        "trailing_stop_level": 137.13,
        "hard_invalidation_level": 118.25,
        "profit_target_t1": 152.45,
        "profit_target_t2": 162.82,
        "stance": "ACCUMULATE (DIP-BUY)",
        "composite_score": 70.8,
        "news_source": "Local Qwen 9B",
        "news_summary": (
            "1. Key Catalysts & Market Drivers:\n"
            "- AI infrastructure demand drives strong revenue growth.\n"
            "- Regulatory probe creates near-term export risk.\n\n"
            "3. News-Based Directional Stance: UP (HIGH)"
        ),
        "qwen_synthesis": {
            "earnings_quality_regime": "PROFITABLE_GROWTH",
            "dip_buying_legitimacy": "HIGH_CONVICTION_DIP",
            "key_catalysts": [
                f"{ticker} AI infrastructure demand fuels revenue growth rally",
                f"{ticker} faces regulatory export probe and premarket drop risk",
            ],
            "immediate_risks": [f"{ticker} margin compression risk if hyperscaler capex slows"],
        },
        "ensemble": {
            "ticker": ticker,
            "stance": "ACCUMULATE (DIP-BUY)",
            "composite_score": 70.8,
            "regime_mode": "DIP_MEAN_REVERSION_REGIME",
            "is_dip_regime": True,
            "price_regime": "NEUTRAL_CONSOLIDATION",
            "dip_support_score": 88.0,
            "dip_buying_legitimacy": "HIGH_CONVICTION_DIP",
            "earnings_quality_regime": "PROFITABLE_GROWTH",
            "exit_strategy": {
                "portfolio_action": "HOLD_TRAIL",
                "trailing_stop_level": 137.13,
                "hard_invalidation_level": 118.25,
                "profit_target_t1": 152.45,
                "profit_target_t2": 162.82,
                "execution_mandate": "Trail stop at $137.13; exit on daily close below floor.",
            },
        },
        "news": [
            {
                "title": f"{ticker} wins multi-billion cloud expansion contract",
                "publisher": "Reuters",
                "snippet": "Revenue visibility rises on strong demand.",
                "catalyst_badge": "PRIMARY WIRE",
                "potency_score": 105.0,
            },
            {
                "title": f"{ticker} faces tariff investigation headwind",
                "publisher": "Bloomberg",
                "snippet": "Export restrictions pose downside risk.",
                "catalyst_badge": "PRIMARY WIRE",
                "potency_score": 95.0,
            },
        ],
        "analysis": "Final Operational Stance: ACCUMULATE\nStrong support.",
    }


def test_orion_stock_slash_command_generic_tickers_and_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(da, "_ddg_search", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_ddg_search must never run for /stock")))

    fetch_calls: list[tuple[str, bool]] = []

    def fake_fetch(sym: str, launch_browser: bool = False):
        fetch_calls.append((sym, launch_browser))
        return _sample_stock_payload(sym), None

    monkeypatch.setattr(da, "fetch_stock_analysis_data", fake_fetch)

    def fake_chat(prompt: str, system: str = "", **kw) -> str:
        # Echo grounded sections cleanly while including <think> to verify stripping
        ticker = "NVDA"
        for line in prompt.splitlines():
            if line.startswith("Analyzer Data for "):
                ticker = line.split("Analyzer Data for ", 1)[1].rstrip(":").strip()
                break
        return (
            f"<think>internal reasoning</think>\n"
            f"**{ticker}** — $142.07 | Stance: ACCUMULATE (DIP-BUY) | Composite Score: 70.8/100\n\n"
            f"**Top Good News (Bullish Catalysts)**\n"
            f"- {ticker} wins multi-billion cloud expansion contract (Reuters)\n\n"
            f"**Top Bad News (Headwinds & Risks)**\n"
            f"- {ticker} faces tariff investigation headwind (Bloomberg)\n\n"
            f"**Dip-Buy Regime**\n"
            f"- Dip Regime: Active | Regime Mode: DIP_MEAN_REVERSION_REGIME | Price Regime: NEUTRAL_CONSOLIDATION\n"
            f"- Dip-Buying Legitimacy: HIGH_CONVICTION_DIP | Dip Support Score: 88.0/100 | RSI(14): 47.6 | 2W Drawdown: -2.6% | Exhaustion: NORMAL_DISTRIBUTION | Earnings Quality: PROFITABLE_GROWTH\n"
            f"- Key Risk Levels: Trailing Stop $137.13 | Hard Invalidation $118.25 | T1 $152.45 / T2 $162.82 | HOLD_TRAIL"
        )

    monkeypatch.setattr(da.client, "chat", fake_chat)

    cases = [
        ("/stock NVDA", "NVDA"),
        ("/stock aapl", "AAPL"),
        ("/stock $TSLA", "TSLA"),
        ("/stock BRK.B", "BRK.B"),
        ("/stock BTC-USD", "BTC-USD"),
        ("/stock nvidia", "NVDA"),
    ]
    for idx, (cmd, expected_sym) in enumerate(cases):
        sid = f"s_orion_stock_{idx}"
        da.reset_session(sid)
        res = da.handle_chat(sid, message=cmd, today=FIXED_TODAY)
        assert res["status"] == "running"
        assert res["assistant_state"] == "searching"
        task = _wait_for_task(res["task_id"])
        assert task["status"] == "completed"
        payload = task["result"]
        assert payload["assistant_state"] == "success"
        msg = payload["message"]
        assert "<think>" not in msg
        assert expected_sym in msg
        assert "Top Good News" in msg
        assert "Top Bad News" in msg
        assert "Dip-Buy Regime" in msg
        assert "DIP_MEAN_REVERSION_REGIME" in msg
        assert "HIGH_CONVICTION_DIP" in msg
        assert "47.6" in msg
        assert "-2.6%" in msg
        assert "NORMAL_DISTRIBUTION" in msg
        assert "$137.13" in msg
        assert payload["card"]["type"] == "web_links"
        assert any(expected_sym in link["url"] for link in payload["card"]["links"])
        assert da._SESSIONS.get_recent_links(sid, "orion")

    assert fetch_calls == [(sym, False) for _, sym in cases]


def test_orion_stock_bare_invalid_offline_and_llm_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(da, "_ddg_search", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("_ddg_search must never run for /stock")))

    # 1. Bare /stock
    da.reset_session("s_stock_edge")
    bare = da.handle_chat("s_stock_edge", message="/stock", today=FIXED_TODAY)
    assert bare["status"] == "completed"
    assert bare["assistant_state"] == "idle"
    assert "Usage: /stock <TICKER>" in bare["message"]

    # 2. Invalid ticker
    inv = da.handle_chat("s_stock_edge", message="/stock invalid!", today=FIXED_TODAY)
    assert inv["status"] == "completed"
    assert inv["assistant_state"] == "idle"
    assert "Invalid ticker" in inv["message"]

    # 3. Offline stock server
    monkeypatch.setattr(
        da,
        "fetch_stock_analysis_data",
        lambda sym, launch_browser=False: (None, "Sir, the stock analyzer Docker container is offline. Please make sure the container is running."),
    )
    off = da.handle_chat("s_stock_edge", message="/stock MSFT", today=FIXED_TODAY)
    assert off["status"] == "running"
    off_task = _wait_for_task(off["task_id"])
    assert off_task["result"]["assistant_state"] == "error"
    assert "offline" in off_task["result"]["message"].lower()

    # 4. LLM failure triggers deterministic fallback with all required sections & regime fields
    monkeypatch.setattr(da, "fetch_stock_analysis_data", lambda sym, launch_browser=False: (_sample_stock_payload(sym), None))
    monkeypatch.setattr(da.client, "chat", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("Groq unavailable")))
    fb = da.handle_chat("s_stock_edge", message="/stock AAPL", today=FIXED_TODAY)
    fb_task = _wait_for_task(fb["task_id"])
    fb_msg = fb_task["result"]["message"]
    assert fb_task["result"]["assistant_state"] == "success"
    for expected in (
        "AAPL",
        "Top Good News (Bullish Catalysts)",
        "Top Bad News (Headwinds & Risks)",
        "Dip-Buy Regime",
        "Dip Regime: Active",
        "DIP_MEAN_REVERSION_REGIME",
        "NEUTRAL_CONSOLIDATION",
        "HIGH_CONVICTION_DIP",
        "88.0/100",
        "RSI(14) 47.6",
        "-2.6%",
        "NORMAL_DISTRIBUTION",
        "PROFITABLE_GROWTH",
        "$137.13",
        "$118.25",
        "$152.45",
        "$162.82",
        "HOLD_TRAIL",
    ):
        assert expected in fb_msg


def test_fetch_stock_analysis_data_and_get_stock_analysis_levels(monkeypatch: pytest.MonkeyPatch) -> None:
    from actions import stock_actions as sa

    monkeypatch.setattr(sa, "ensure_llm_connected", lambda: True)
    browser_calls: list[bool] = []
    monkeypatch.setattr(sa, "open_dashboard", lambda: browser_calls.append(True))

    requested_urls: list[str] = []

    class FakeResp:
        def __init__(self, status_code: int, payload: dict | None = None, text: str = "") -> None:
            self.status_code = status_code
            self._payload = payload or {}
            self.text = text

        def json(self):
            return self._payload

    def fake_get(url: str, timeout: int = 120):
        requested_urls.append(url)
        return FakeResp(200, _sample_stock_payload("AAPL"))

    monkeypatch.setattr(sa.requests, "get", fake_get)

    data, err = sa.fetch_stock_analysis_data("appl", launch_browser=False)
    assert err is None and data is not None and data["ticker"] == "AAPL"
    assert requested_urls[-1].endswith("/analyze/AAPL")
    assert browser_calls == []

    summary_text = sa.get_stock_analysis("fb", launch_browser=True)
    assert requested_urls[-1].endswith("/analyze/META")
    assert browser_calls == [True]
    assert "DIP_MEAN_REVERSION_REGIME" in summary_text
    assert "Dip Regime (is_dip_regime): ACTIVE" in summary_text
    assert "HIGH_CONVICTION_DIP" in summary_text
    assert "NORMAL_DISTRIBUTION" in summary_text

    monkeypatch.setattr(sa.requests, "get", lambda *a, **kw: FakeResp(404, text="Ticker not found"))
    d404, e404 = sa.fetch_stock_analysis_data("ZZZZ", launch_browser=False)
    assert d404 is None and "not found" in (e404 or "").lower()

    monkeypatch.setattr(sa.requests, "get", lambda *a, **kw: (_ for _ in ()).throw(sa.requests.exceptions.Timeout()))
    d_to, e_to = sa.fetch_stock_analysis_data("AAPL", launch_browser=False)
    assert d_to is None and "timed out" in (e_to or "").lower()

    monkeypatch.setattr(sa.requests, "get", lambda *a, **kw: (_ for _ in ()).throw(sa.requests.exceptions.ConnectionError()))
    d_ce, e_ce = sa.fetch_stock_analysis_data("AAPL", launch_browser=False)
    assert d_ce is None and "offline" in (e_ce or "").lower()


def test_flight_search_card_includes_discounts_and_student_chip(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_disc_chip")
    from actions.flight_discounts import match_flight_discounts

    sample_discounts = match_flight_discounts(["Qatar Airways"], profile={"student": False})
    sample_result = _sample_structured_flight(
        discounts=sample_discounts,
        search_params={
            "origin": "YOW",
            "destination": "DXB",
            "mode": "range",
            "trip_type": "round_trip",
            "window_start": "2026-12-03",
            "window_end": "2026-12-31",
            "search_month": "December 2026",
            "trip_days": 14,
            "carry_on": 0,
            "checked_bags": 0,
            "currency": "CAD",
            "student": False,
        },
    )

    search_calls = {"count": 0}

    def fake_search(params, on_progress=None, allow_open_browser=False):
        search_calls["count"] += 1
        return sample_result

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
    monkeypatch.setattr(da, "flight_finder_structured", fake_search)

    res = da.handle_chat(
        session_id="s_disc_chip",
        message="find the cheapest trip from Ottawa to Dubai this month for 2 weeks",
        today=FIXED_TODAY,
    )
    assert res["status"] == "running"
    task = _wait_for_task(res["task_id"])
    payload = task["result"]
    assert payload["card"]["type"] == "flight_search"
    assert any(d["program_name"] == "Qatar Airways Student Club" for d in payload["card"]["data"]["discounts"])

    student_chip = next((c for c in payload["followups"] if c["label"] == "Check student discounts"), None)
    assert student_chip is not None
    assert student_chip["action"]["type"] == "check_student_discounts"

    # Clicking the chip runs offline without re-invoking flight_finder_structured
    disc_res = da.handle_chat("s_disc_chip", action=student_chip["action"], today=FIXED_TODAY)
    assert disc_res["status"] == "completed"
    assert search_calls["count"] == 1
    assert "Qatar Airways Student Club" in disc_res["message"]


def test_poll_status_exposes_quota_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from actions import flight_providers as fp

    monkeypatch.setattr(da, "POLL_STATE_FILE", tmp_path / "flight_poll_state.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_PATH", tmp_path / "flight_api_quota.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_LOCK_PATH", tmp_path / ".flight_api_quota.lock")

    status = da.get_poll_status()
    assert status["quota_paused"] is False
    assert status["quota_pause_reason"] is None
    assert status["schedule"] == ["17:00", "20:30"]
    quota = status["quota"]
    assert quota["monthly_limit"] == 250
    assert quota["poll_budget_limit"] == 150
    assert quota["used"] == 0
    assert quota["remaining"] == 250
    assert quota["poll_remaining"] == 150
    assert quota["exhausted"] is False


def test_assistant_bug_fix_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from actions import flight_providers as fp

    # 1. Alias same-airport rejection
    assert da._parse_route_text("flights from Kathmandu to Nepal") == (None, None)

    # 2. _shift_slots_month shifts end_month cleanly on multi-month ranges
    shifted = da._shift_slots_month(
        {"search_month": "May 2027", "end_month": "June 2027"},
        delta_months=1,
        today=FIXED_TODAY,
    )
    assert shifted["search_month"] == "June 2027"
    assert shifted["end_month"] == "July 2027"

    # 3. Exact-mode refine_flight duration chip recomputes return_date
    da.reset_session("s_exact_refine")
    seen_params: list[dict] = []
    monkeypatch.setattr(
        da,
        "flight_finder_structured",
        lambda p, on_progress=None, allow_open_browser=False: seen_params.append(dict(p)) or _sample_structured_flight(search_params=p),
    )
    res = da.handle_chat(
        "s_exact_refine",
        action={
            "type": "refine_flight",
            "payload": {
                "origin": "YYC",
                "destination": "KTM",
                "mode": "exact",
                "date": "2027-09-01",
                "return_date": "2027-09-15",
                "trip_type": "round_trip",
                "trip_days": 7,
            },
        },
        today=FIXED_TODAY,
    )
    _wait_for_task(res["task_id"])
    assert seen_params[-1]["return_date"] == "2027-09-08"

    # 4. get_poll_status reflects ledger exhaustion even before poller ticks
    monkeypatch.setattr(da, "POLL_STATE_FILE", tmp_path / "flight_poll_state.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_PATH", tmp_path / "flight_api_quota.json")
    monkeypatch.setattr(fp, "DEFAULT_QUOTA_LOCK_PATH", tmp_path / ".flight_api_quota.lock")
    ledger = fp.FlightQuotaLedger(
        quota_path=tmp_path / "flight_api_quota.json",
        lock_path=tmp_path / ".flight_api_quota.lock",
    )
    ledger.mark_exhausted("Monthly limit reached")
    st = da.get_poll_status()
    assert st["quota_paused"] is True
    assert "limit" in (st["quota_pause_reason"] or "").lower()


def test_preferred_window_parsing_forwarding_and_range_chips(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Typo month & sub-month phrase extraction
    w_typo = da._parse_travel_window_text("mid Septemeber", today=FIXED_TODAY)
    assert w_typo["mode"] == "range"
    assert w_typo["search_month"] == "September"
    assert w_typo["preferred_window"] == "mid"

    w_beg = da._parse_travel_window_text("beginning of the month", today=FIXED_TODAY)
    assert w_beg["mode"] == "range"
    assert w_beg["search_month"] == "December 2026"
    assert w_beg["preferred_window"] == "beginning"

    w_end = da._parse_travel_window_text("near end of month", today=FIXED_TODAY)
    assert w_end["mode"] == "range"
    assert w_end["search_month"] == "December 2026"
    assert w_end["preferred_window"] == "end"

    # Route parser stops cleanly before preferred_window phrases
    assert da._parse_route_text("flights from Ottawa to Dubai mid Septemeber for 2 weeks") == ("Ottawa", "Dubai")
    assert da._parse_route_text("from Ottawa to Dubai near end of month for 2 weeks") == ("Ottawa", "Dubai")

    # _shift_slots_month preserves preferred_window
    shifted = da._shift_slots_month(
        {"search_month": "September 2027", "preferred_window": "mid"},
        delta_months=1,
        today=FIXED_TODAY,
    )
    assert shifted["search_month"] == "October 2027"
    assert shifted["preferred_window"] == "mid"

    # 2. Chat forwards preferred_window to flight_finder_structured and returns bucket chips + Get Coupon
    da.reset_session("s_pref_win")
    monkeypatch.setattr(da.client, "chat_json", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("offline")))
    captured_search: list[dict] = []
    captured_track: list[dict] = []

    def fake_search(params, on_progress=None, allow_open_browser=False):
        captured_search.append(dict(params))
        return _sample_structured_flight(
            search_params={**params, "mode": "range", "preferred_window": params.get("preferred_window")},
            preferred_window=params.get("preferred_window"),
            price_ranges=[
                {"bucket": "beginning", "label": "Beginning (Sep 1–10)", "min_price": 1940, "max_price": 2010, "selected": False},
                {"bucket": "mid", "label": "Mid (Sep 11–20)", "min_price": 1890, "max_price": 1985, "selected": True},
                {"bucket": "end", "label": "End (Sep 21–30)", "min_price": 1960, "max_price": 2120, "selected": False},
            ],
        )

    monkeypatch.setattr(da, "flight_finder_structured", fake_search)
    monkeypatch.setattr(
        da,
        "add_flight_tracker",
        lambda **kw: captured_track.append(kw) or {"status": "success", "tracker": {"id": "ft_mid"}, "message": "Tracking."},
    )
    monkeypatch.setattr(da, "list_flight_trackers_structured", lambda include_expired=False: [])

    res = da.handle_chat(
        "s_pref_win",
        message="find cheapest flights from Ottawa to Dubai mid Septemeber for 2 weeks",
        today=FIXED_TODAY,
    )
    assert res["status"] == "running"
    task = _wait_for_task(res["task_id"])
    assert captured_search[0]["preferred_window"] == "mid"
    assert captured_search[0]["search_month"] == "September"

    labels = [c["label"] for c in task["result"]["followups"]]
    assert any("Beginning" in lbl for lbl in labels)
    assert any("End" in lbl for lbl in labels)
    assert not any(lbl.startswith("Mid") for lbl in labels)
    assert "Get Coupon" in labels
    assert "Check student discounts" in labels

    # 3. Tracking from context preserves preferred_window
    r_trk = da.handle_chat("s_pref_win", message="track this route", today=FIXED_TODAY)
    assert r_trk["assistant_state"] == "awaiting_followup"
    r_trk2 = da.handle_chat("s_pref_win", action=r_trk["followups"][0]["action"], today=FIXED_TODAY)
    _wait_for_task(r_trk2["task_id"])
    assert captured_track[0]["preferred_window"] == "mid"


def test_unified_get_coupon_and_check_student_discounts_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    da.reset_session("s_coupons")
    monkeypatch.setattr(da, "get_travel_prefs", lambda: {"student": False, "card_programs": [], "show_web_coupon_links": True})

    # 1. get_coupon from flight search result (catalog + coupon lookup links)
    res_qatar = da.handle_chat(
        "s_coupons",
        action={"type": "get_coupon", "payload": {"airlines": ["Qatar Airways"]}},
        today=FIXED_TODAY,
    )
    assert res_qatar["status"] == "completed"
    assert res_qatar["assistant_state"] == "success"
    urls = [link["url"] for link in res_qatar["card"]["links"]]
    assert any("qatarairways.com" in u for u in urls)
    assert any("simplycodes.com/store/qatar-airways" in u for u in urls)

    # 2. get_coupon from a tracked route (tracker_id) with non-catalog carrier ("WestJet")
    monkeypatch.setattr(
        da,
        "list_flight_trackers_structured",
        lambda include_expired=False: [
            {
                "id": "ft_wj_1",
                "status": "ACTIVE",
                "origin": "YOW",
                "destination": "YYC",
                "best_airline": "WestJet",
                "airline": None,
                "discounts": [],
            }
        ],
    )
    res_trk = da.handle_chat(
        "s_coupons",
        action={"type": "get_coupon", "payload": {"tracker_id": "ft_wj_1"}},
        today=FIXED_TODAY,
    )
    assert res_trk["status"] == "completed"
    assert res_trk["assistant_state"] == "success"
    assert any("simplycodes.com/store/westjet" in link["url"] for link in res_trk["card"]["links"])

    # 3. check_student_discounts on non-catalog carrier does NOT mislabel coupon_lookup as a student discount
    res_stu_wj = da.handle_chat(
        "s_coupons",
        action={"type": "check_student_discounts", "payload": {"airlines": ["WestJet"]}},
        today=FIXED_TODAY,
    )
    assert res_stu_wj["status"] == "completed"
    assert "no verified student discount" in res_stu_wj["spoken"].lower()
    assert "verified discount available" not in res_stu_wj["spoken"].lower()
    assert any("simplycodes.com/store/westjet" in link["url"] for link in res_stu_wj["card"]["links"])


def _invoke_real_get(path: str, authed: bool = True) -> tuple[int, dict[str, str], bytes]:
    handler = orion_dashboard.DashboardRequestHandler.__new__(orion_dashboard.DashboardRequestHandler)
    handler.path = path
    handler.headers = {}
    handler.rfile = io.BytesIO(b"")
    handler.wfile = io.BytesIO()
    handler._check_auth = lambda: authed

    captured_status = {"code": 0}
    captured_headers: dict[str, str] = {}

    handler.send_response = lambda code, message=None: captured_status.__setitem__("code", code)
    handler.send_header = lambda k, v: captured_headers.__setitem__(k.lower(), v)
    handler.end_headers = lambda: None

    handler.do_GET()
    return captured_status["code"], captured_headers, handler.wfile.getvalue()


def test_format_stock_record_synchronized_schema_and_chart_cache_buster() -> None:
    payload = _sample_stock_payload("NVDA")
    payload.update({
        "market_session": "After-hours",
        "regular_price": 141.50,
        "overnight_futures": "+0.4%",
        "sma_50": 135.2,
        "sma_200": 128.4,
        "vision_scores": {"pattern": "bull_flag"},
        "thinking_process": "reasoning steps",
        "timestamp_str": "2026-12-31 12:00:00 EST",
        "timestamp_epoch": 1767200400.7,
    })

    rec = orion_dashboard._format_stock_record(payload)
    expected_keys = {
        "symbol", "price", "stance", "composite_score", "range", "news_call",
        "raw_analysis", "chart_url", "market_session", "regular_price",
        "overnight_futures", "sma_50", "sma_200", "rsi_14", "drawdown_2w_pct",
        "exhaustion_label", "is_dip_regime", "price_regime", "portfolio_action",
        "exit_strategy", "trailing_stop_level", "hard_invalidation_level",
        "profit_target_t1", "profit_target_t2", "fundamentals", "qwen_synthesis",
        "ensemble", "vision_scores", "thinking_process", "timestamp_str",
        "timestamp_epoch",
    }
    assert set(rec.keys()) == expected_keys
    assert rec["symbol"] == "NVDA"
    assert rec["price"] == 142.07
    assert rec["chart_url"] == "/api/stock/chart?ticker=NVDA&v=1767200400"
    assert rec["is_dip_regime"] is True
    assert rec["price_regime"] == "NEUTRAL_CONSOLIDATION"
    assert rec["portfolio_action"] == "HOLD_TRAIL"
    assert rec["trailing_stop_level"] == 137.13
    assert rec["hard_invalidation_level"] == 118.25
    assert rec["profit_target_t1"] == 152.45
    assert rec["profit_target_t2"] == 162.82
    assert rec["vision_scores"] == {"pattern": "bull_flag"}
    assert rec["timestamp_str"] == "2026-12-31 12:00:00 EST"
    assert rec["timestamp_epoch"] == 1767200400.7

    # Without numeric timestamp_epoch, chart_url omits &v=
    no_ts_payload = _sample_stock_payload("AAPL")
    rec_no_ts = orion_dashboard._format_stock_record(no_ts_payload)
    assert rec_no_ts["chart_url"] == "/api/stock/chart?ticker=AAPL"
    assert rec_no_ts["timestamp_epoch"] is None

    # Nested ensemble fallbacks and zero composite_score preservation
    nested_payload = {
        "ticker": "MSFT",
        "current_price": 410.0,
        "composite_score": 0.0,
        "ensemble": {
            "stance": "NEUTRAL",
            "is_dip_regime": False,
            "price_regime": "UPTREND",
            "exit_strategy": {
                "portfolio_action": "WAIT",
                "trailing_stop_level": 400.0,
                "hard_invalidation_level": 390.0,
                "profit_target_t1": 425.0,
                "profit_target_t2": 440.0,
            },
        },
    }
    rec_nested = orion_dashboard._format_stock_record(nested_payload)
    assert rec_nested["composite_score"] == 0.0
    assert rec_nested["is_dip_regime"] is False
    assert rec_nested["price_regime"] == "UPTREND"
    assert rec_nested["portfolio_action"] == "WAIT"
    assert rec_nested["trailing_stop_level"] == 400.0


def test_stock_history_analyze_and_chart_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    from actions import stock_actions as sa

    class FakeUrlRes:
        def __init__(self, body: bytes, status: int = 200) -> None:
            self._body = body
            self.status = status

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    # 1. /api/stock/history returns up to 10 synchronized items + no-cache headers
    raw_history = []
    for idx in range(12):
        item = _sample_stock_payload(f"SYM{idx}")
        item["timestamp_str"] = f"2026-12-31 12:{idx:02d}:00"
        item["timestamp_epoch"] = 1767200000 + idx
        raw_history.append(item)

    captured_calls: list[tuple[str, int | float | None]] = []

    def fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        captured_calls.append((url, timeout))
        if url.endswith("/api/history"):
            return FakeUrlRes(json.dumps(raw_history).encode("utf-8"))
        if "/analyze/" in url:
            payload = _sample_stock_payload("NVDA")
            payload["timestamp_str"] = "2026-12-31 12:30:00"
            payload["timestamp_epoch"] = 1767201800
            return FakeUrlRes(json.dumps(payload).encode("utf-8"))
        if url.endswith("/charts/NVDA_chart.png"):
            return FakeUrlRes(b"\x89PNG\r\n\x1a\nFAKEPNG")
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(orion_dashboard.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(orion_dashboard, "ensure_llm_connected", lambda: True)

    h_status, h_headers, h_body = _invoke_real_get("/api/stock/history", authed=True)
    assert h_status == 200
    assert h_headers["cache-control"] == "no-cache, no-store, must-revalidate"
    hist_items = json.loads(h_body.decode("utf-8"))
    assert len(hist_items) == 10
    assert hist_items[0]["symbol"] == "SYM0"
    assert hist_items[0]["chart_url"] == "/api/stock/chart?ticker=SYM0&v=1767200000"
    assert hist_items[9]["symbol"] == "SYM9"

    # 2. /api/stock uses 150s timeout, emits identical schema, and sets no-cache headers
    s_status, s_headers, s_body = _invoke_real_get("/api/stock?symbol=NVDA", authed=True)
    assert s_status == 200
    assert s_headers["cache-control"] == "no-cache, no-store, must-revalidate"
    analyze_call = next(c for c in captured_calls if "/analyze/NVDA" in c[0])
    assert analyze_call[1] == 150
    stock_item = json.loads(s_body.decode("utf-8"))
    assert set(stock_item.keys()) == set(hist_items[0].keys())
    assert stock_item["chart_url"] == "/api/stock/chart?ticker=NVDA&v=1767201800"
    assert stock_item["timestamp_str"] == "2026-12-31 12:30:00"
    assert stock_item["is_dip_regime"] is True

    # 3. /api/stock/chart sets strict anti-cache headers on proxied PNG
    c_status, c_headers, c_body = _invoke_real_get("/api/stock/chart?ticker=NVDA&v=1767201800", authed=False)
    assert c_status == 200
    assert c_headers["content-type"] == "image/png"
    assert c_headers["cache-control"] == "no-cache, no-store, must-revalidate"
    assert c_headers["pragma"] == "no-cache"
    assert c_headers["expires"] == "0"
    assert c_body.startswith(b"\x89PNG")

    # 4. stock_actions.fetch_stock_analysis_data uses 150s timeout
    monkeypatch.setattr(sa, "ensure_llm_connected", lambda: True)
    recorded_sa_timeouts: list[int | float | None] = []

    class FakeRequestsResp:
        status_code = 200
        text = ""

        def json(self):
            return _sample_stock_payload("NVDA")

    def fake_requests_get(url: str, timeout=None):
        recorded_sa_timeouts.append(timeout)
        return FakeRequestsResp()

    monkeypatch.setattr(sa.requests, "get", fake_requests_get)
    sa_data, sa_err = sa.fetch_stock_analysis_data("NVDA", launch_browser=False)
    assert sa_err is None and sa_data is not None
    assert recorded_sa_timeouts == [150]


def test_stock_error_paths_and_chart_no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error

    monkeypatch.setattr(orion_dashboard, "ensure_llm_connected", lambda: True)

    def raise_404(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"detail":"Not found"}'))

    monkeypatch.setattr(orion_dashboard.urllib.request, "urlopen", raise_404)
    st_404, hdr_404, body_404 = _invoke_real_get("/api/stock?symbol=ZZZZ", authed=True)
    assert st_404 == 200
    assert hdr_404["cache-control"] == "no-cache, no-store, must-revalidate"
    err_404 = json.loads(body_404.decode("utf-8"))
    assert err_404["stance"] == "INVALID"
    assert err_404["chart_url"] is None

    def raise_504(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            504,
            "Gateway Timeout",
            {},
            io.BytesIO(b'{"detail":"Timed out waiting for in-flight analysis"}'),
        )

    monkeypatch.setattr(orion_dashboard.urllib.request, "urlopen", raise_504)
    st_504, hdr_504, body_504 = _invoke_real_get("/api/stock?symbol=NVDA", authed=True)
    assert st_504 == 504
    assert hdr_504["cache-control"] == "no-cache, no-store, must-revalidate"
    assert json.loads(body_504.decode("utf-8"))["error"] == "Timed out waiting for in-flight analysis"

    c_bad_st, c_bad_hdr, _ = _invoke_real_get("/api/stock/chart?ticker=INVALID!!", authed=False)
    assert c_bad_st == 400
    assert c_bad_hdr["cache-control"] == "no-cache, no-store, must-revalidate"

    c_404_st, c_404_hdr, _ = _invoke_real_get("/api/stock/chart?ticker=ZZZZ", authed=False)
    assert c_404_st == 404
    assert c_404_hdr["cache-control"] == "no-cache, no-store, must-revalidate"
