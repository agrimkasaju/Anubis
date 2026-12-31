import asyncio
import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from actions import flight_finder as ff
from actions import flight_tracker as ft


def test_build_google_flights_url_explicit_one_way_vs_round_trip():
    one_way_url = ff._build_google_flights_url("YOW", "DEL", "2027-09-01", trip_type="one_way")
    assert one_way_url.startswith("https://www.google.ca/travel/flights")
    assert "One+way+flights+from+YOW+to+DEL+on+2027-09-01" in one_way_url
    assert "returning+" not in one_way_url
    assert "curr=CAD" in one_way_url
    assert "gl=CA" in one_way_url

    rt_url = ff._build_google_flights_url(
        "YOW", "DEL", "2027-09-01", return_date="2027-09-15", trip_type="round_trip", currency="USD"
    )
    assert rt_url.startswith("https://www.google.ca/travel/flights")
    assert "Flights+from+YOW+to+DEL+on+2027-09-01+returning+2027-09-15" in rt_url
    assert "One+way" not in rt_url
    assert "curr=USD" in rt_url


def test_parse_flight_card_canadian_dollars_and_defaults():
    cad_card = ff._parse_flight_card(
        "From 1232 Canadian dollars. 1 stop flight with Air France. Leaves Ottawa at 5:15 PM and arrives Delhi at 12:45 AM. Total duration 22 hr.",
        "",
    )
    assert cad_card["price"] == "$1232"
    assert cad_card["currency"] == "CAD"

    fallback_card = ff._parse_flight_card("", "5:15 PM - 12:45 AM\n22h\n1 stop\nCA$1,232")
    assert fallback_card["price"] == "$1,232"
    assert fallback_card["currency"] == "CAD"


def test_normalize_location_and_date_year_rollover():
    code, note = ff._normalize_location("India")
    assert code == "DEL"
    assert "DEL" in note

    nepal_code, nepal_note = ff._normalize_location("Nepal")
    assert nepal_code == "KTM"
    assert "KTM" in nepal_note

    same, note2 = ff._normalize_location("YOW")
    assert same == "YOW"
    assert note2 is None

    dec1 = datetime(2026, 12, 1)
    assert ff._parse_date("January 5", today=dec1) == "2027-01-05"

    # LLM passing current-year past month ('May 2026' in Dec 2026) rolls to May 2027 instead of clamping to Dec 2026
    dec2 = datetime(2026, 12, 2)
    res_may = ff._resolve_search_window(
        {"origin": "Calgary", "destination": "Nepal", "mode": "range", "search_month": "May 2026", "trip_days": "21"},
        today=dec2,
    )
    assert res_may["kind"] == "range"
    assert res_may["window_start"] == "2027-05-01"
    assert res_may["window_end"] == "2027-05-31"
    assert res_may["durations"] == [21]

    # Older historical years return an explicit error
    res_old = ff._resolve_search_window(
        {"origin": "Calgary", "destination": "Nepal", "mode": "range", "search_month": "May 2024", "trip_days": "21"},
        today=dec2,
    )
    assert res_old["kind"] == "error"


def test_booking_horizon_fast_fail_and_partial_clamp():
    today = datetime(2026, 12, 1)

    # 394 days out (e.g. 2027-09-01 + 120 days) -> return date beyond 329d fast-fails
    res_ret = ff._resolve_search_window(
        {"origin": "Ottawa", "destination": "India", "date": "2027-09-01", "return_date": "2027-12-30"},
        today=today,
    )
    assert res_ret["kind"] == "error"
    assert "329-day" in res_ret["message"]

    # Range spanning Sep–Dec 2027 clamps window_end to max bookable date (2027-10-26)
    res_range = ff._resolve_search_window(
        {
            "origin": "Ottawa",
            "destination": "India",
            "mode": "range",
            "search_month": "September 2027",
            "end_month": "December 2027",
            "trip_days": "14",
        },
        today=today,
    )
    assert res_range["kind"] == "range"
    assert res_range["window_start"] == "2027-09-01"
    assert res_range["window_end"] == "2027-10-26"
    assert res_range["horizon_note"] is not None


def test_clarification_gate_and_one_way_window_guard():
    today = datetime(2026, 12, 1)

    # Ambiguous month query without trip_days or one_way asks first (<50ms, no browser)
    res_ambig = ff._resolve_search_window(
        {"origin": "Ottawa", "destination": "India", "mode": "range", "search_month": "September 2027"},
        today=today,
    )
    assert res_ambig["kind"] == "clarification_needed"
    assert "CLARIFICATION_NEEDED" in res_ambig["message"]

    # One-way range where return_date was mistakenly populated gets auto-repaired to one_way window
    res_ow_win = ff._resolve_search_window(
        {
            "origin": "Ottawa",
            "destination": "DEL",
            "trip_type": "one_way",
            "date": "2027-09-01",
            "return_date": "2027-09-05",
        },
        today=today,
    )
    assert res_ow_win["kind"] == "range"
    assert res_ow_win["trip_type"] == "one_way"
    assert res_ow_win["window_start"] == "2027-09-01"
    assert res_ow_win["window_end"] == "2027-09-05"
    assert res_ow_win["durations"] == [None]

    # Cross-year month span Dec -> Feb
    res_cross = ff._resolve_search_window(
        {
            "origin": "YOW",
            "destination": "DEL",
            "mode": "range",
            "search_month": "December 2026",
            "end_month": "February",
            "trip_days": "2 weeks",
        },
        today=today,
    )
    assert res_cross["kind"] == "range"
    assert res_cross["window_start"] == "2026-12-01"
    assert res_cross["window_end"] == "2027-02-28"
    assert res_cross["durations"] == [14]
    assert ff._parse_trip_days("1 week, 2 weeks, 1 month") == [7, 14, 30]


def test_format_spoken_never_mislabels_round_trip_as_one_way():
    outbound = [{"airline": "United", "departure": "6:00 PM", "arrival": "8:00 PM", "duration": "20h", "stops": 1, "price": "$1511", "currency": "USD"}]
    msg = ff._format_spoken(
        outbound,
        returning=[],
        origin="YOW",
        destination="DEL",
        date="2027-09-01",
        return_date="2027-09-05",
        trip_type="round_trip",
    )
    assert "one-way" not in msg.lower()
    assert "round-trip" in msg.lower() or "round trip" in msg.lower()


def test_open_browser_uses_cached_urls_safely(tmp_path, monkeypatch):
    cache_path = tmp_path / "last_flight_search.json"
    monkeypatch.setattr(ff, "LAST_SEARCH_CACHE_PATH", cache_path)

    ff._save_search_cache({
        "origin": "YOW",
        "destination": "DEL",
        "date": "2027-09-01",
        "return_date": None,
        "trip_type": "one_way",
        "price": "$1232",
        "currency": "CAD",
        "airline": "Air France",
        "page_url": "https://www.google.ca/travel/flights?q=One+way+flights+from+YOW+to+DEL+on+2027-09-01&curr=CAD&gl=CA",
    })
    ff._save_search_cache({
        "origin": "YOW",
        "destination": "DEL",
        "date": "2027-09-01",
        "return_date": "2027-09-15",
        "trip_type": "round_trip",
        "price": "$1890",
        "currency": "CAD",
        "airline": "United",
        "page_url": "https://www.google.ca/travel/flights?q=Flights+from+YOW+to+DEL+on+2027-09-01+returning+2027-09-15&curr=CAD&gl=CA",
    })

    opened = []
    monkeypatch.setattr(ff.webbrowser, "open", lambda u: opened.append(u) or True)

    msg = ff.flight_finder({"origin": "YOW", "destination": "DEL", "open_browser": True, "trip_type": "one_way"})
    assert "one-way" in msg.lower()
    assert "One+way" in opened[0]
    assert ff._open_url_in_browser("https://www.google.ca/travel/flights?q=test") is True
    assert ff._open_url_in_browser("https://www.google.com/travel/flights?q=test") is True
    assert ff._open_url_in_browser("https://evil.example.com/") is False

    # Verify mode="open_browser" both without date and with date hint (without calling Playwright scraper)
    ff._save_search_cache({
        "origin": "Ottawa",
        "destination": "Dubai",
        "date": "2026-12-05",
        "return_date": "2026-12-12",
        "trip_type": "round_trip",
        "is_range": True,
        "price": "$1730",
        "currency": "CAD",
        "airline": "Air Canada",
        "page_url": "https://www.google.ca/travel/flights?q=Flights+from+Ottawa+to+Dubai+on+2026-12-05+returning+2026-12-12&curr=CAD&gl=CA",
    })
    monkeypatch.setattr(ff, "scrape_flights_headless", lambda **kwargs: (_ for _ in ()).throw(AssertionError("Should not scrape")))

    opened.clear()
    msg2 = ff.flight_finder({"origin": "Ottawa", "destination": "Dubai", "mode": "open_browser"})
    assert "round-trip" in msg2.lower()
    assert "2026-12-12" in opened[0]

    opened.clear()
    msg3 = ff.flight_finder({"origin": "Ottawa", "destination": "Dubai", "mode": "open_browser", "date": "2026-12-05"})
    assert "round-trip" in msg3.lower()
    assert "2026-12-12" in opened[0]


def test_flight_finder_range_mocked_formats_price_band_and_caches(tmp_path, monkeypatch):
    cache_path = tmp_path / "last_flight_search.json"
    monkeypatch.setattr(ff, "LAST_SEARCH_CACHE_PATH", cache_path)

    fake_scan = {
        "status": "success",
        "origin": "YOW",
        "destination": "DEL",
        "trip_type": "round_trip",
        "window_start": "2027-05-01",
        "window_end": "2027-06-30",
        "currency": "CAD",
        "durations": [
            {
                "trip_days": 14,
                "daily_fares": {"2027-05-05": 1180, "2027-05-12": 1220, "2027-06-01": 1590},
                "price_min": 1180,
                "price_low_ceiling": 1220,
                "price_median": 1220,
                "price_max": 1590,
                "top_dates": [
                    {"date": "2027-05-05", "return_date": "2027-05-19", "grid_price": 1180},
                    {"date": "2027-05-12", "return_date": "2027-05-26", "grid_price": 1220},
                ],
                "verified_best": {
                    "date": "2027-05-05",
                    "return_date": "2027-05-19",
                    "price": "$1180",
                    "price_int": 1180,
                    "airline": "United",
                    "stops": 1,
                    "duration": "21h 10m",
                    "separate_tickets": False,
                    "outbound": [],
                    "returning": [],
                    "page_url": "https://www.google.com/travel/flights?q=Flights+from+YOW+to+DEL+on+2027-05-05+returning+2027-05-19",
                },
            }
        ],
    }

    monkeypatch.setattr(ff, "scan_flexible_range", lambda **kwargs: fake_scan)
    stages = []
    out = ff.flight_finder(
        {
            "origin": "Ottawa",
            "destination": "India",
            "mode": "range",
            "search_month": "May 2027",
            "end_month": "June 2027",
            "trip_days": "2 weeks",
        },
        on_progress=stages.append,
    )

    assert "DEL" in out
    assert "$1180 to $1220 CAD" in out
    assert "2027-05-05" in out and "2027-05-19" in out
    assert "United" in out
    assert len(stages) == 1
    saved = json.loads(cache_path.read_text())
    assert saved["latest"]["price"] == "$1180"
    assert saved["latest"]["currency"] == "CAD"


def test_flexible_and_legacy_flight_tracker_lifecycle(tmp_path, monkeypatch):
    trackers_path = tmp_path / "flight_trackers.json"
    monkeypatch.setattr(ft, "TRACKERS_FILE", trackers_path)
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", tmp_path / ".flight_trackers.lock")
    monkeypatch.setattr(ft, "sync_price_drop_to_calendar", lambda **kwargs: (True, "http://cal"))
    monkeypatch.setattr(ft, "_send_desktop_notification", lambda title, body: None)

    future_exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%dT23:59:59")
    # Seed a legacy exact tracker (missing mode/trip_type) to prove backward compatibility
    legacy_data = {
        "trackers": [
            {
                "id": "ft_legacy1",
                "status": "ACTIVE",
                "created_at": "2026-12-01T10:00:00",
                "expires_at": future_exp,
                "origin": "Ottawa",
                "destination": "Calgary",
                "date": (datetime.now() + timedelta(days=20)).strftime("%Y-%m-%d"),
                "return_date": None,
                "baseline_price": 450,
                "lowest_seen_price": 450,
                "currency": "USD",
                "best_airline": "WestJet",
                "history": [],
            }
        ]
    }
    trackers_path.write_text(json.dumps(legacy_data))

    assert "Calgary" in ft.list_flight_trackers()

    # Poll legacy one-way tracker -> verifies trip_type="one_way" is passed
    called_types = []

    def fake_search(**kwargs):
        called_types.append(kwargs.get("trip_type"))
        if kwargs.get("destination") == "DEL":
            return (
                [{"airline": "United", "price": "$1120", "stops": 1}],
                [],
                "https://www.google.com/travel/flights?q=flex",
                None,
            )
        return (
            [{"airline": "Porter", "price": "$390", "stops": 0}],
            [],
            "https://www.google.com/travel/flights?q=One+way",
            None,
        )

    monkeypatch.setattr(ft, "search_flights", fake_search)
    alert = ft.poll_tracker(ft.get_active_trackers()[0])
    assert called_types == ["one_way"]
    assert alert is not None and alert["new_price"] == 390

    # Flexible tracker missing duration -> clarification_needed
    clar = ft.add_flight_tracker(origin="YOW", destination="India", mode="flexible", search_month="May 2027")
    assert clar["status"] == "clarification_needed"

    # Flexible tracker creation + poll price drop
    scan_calls = [0]

    def fake_scan(**kwargs):
        scan_calls[0] += 1
        p = 1250 if scan_calls[0] == 1 else 1120
        return {
            "status": "success",
            "origin": "YOW",
            "destination": "DEL",
            "trip_type": "round_trip",
            "window_start": kwargs["window_start"],
            "window_end": kwargs["window_end"],
            "currency": kwargs.get("currency", "CAD"),
            "durations": [{
                "trip_days": 14,
                "price_min": p,
                "price_low_ceiling": p + 60,
                "verified_best": {
                    "date": "2027-05-05",
                    "return_date": "2027-05-19",
                    "price": f"${p}",
                    "price_int": p,
                    "airline": "United",
                    "outbound": [],
                    "returning": [],
                    "page_url": "https://www.google.com/travel/flights?q=flex",
                },
            }],
        }

    monkeypatch.setattr(ft, "scan_flexible_range", fake_scan)
    created = ft.add_flight_tracker(
        origin="YOW",
        destination="India",
        mode="flexible",
        search_month="May 2027",
        trip_days="14",
    )
    assert created["status"] == "success"
    assert created["tracker"]["destination"] == "DEL"
    assert created["tracker"]["mode"] == "flexible"
    assert created["tracker"]["currency"] == "CAD"

    flex_tracker = [t for t in ft.get_active_trackers() if t.get("mode") == "flexible"][0]
    flex_alert = ft.poll_tracker(flex_tracker)
    assert flex_alert is not None
    assert flex_alert["new_price"] == 1120
    assert "CAD" in flex_alert["spoken_alert"]
    assert "2027-05-05" in flex_alert["spoken_alert"]


@pytest.mark.asyncio
async def test_jarvis_live_progress_feedback_runs_and_cleans_up():
    try:
        from main import JarvisLive
    except ImportError as exc:
        pytest.skip(f"Desktop main.py runtime dependency unavailable in this venv: {exc}")

    logs = []
    ui = MagicMock()
    ui.muted = False
    ui._win = MagicMock()
    ui._win.isVisible.return_value = True
    ui._win.isMinimized.return_value = False
    ui.write_log = logs.append

    live = JarvisLive(ui)
    live._spoke_before_tool_call = False

    with patch.object(live, "_play_progress_cue") as cue_mock:
        import time as _t

        def slow_fn(cb):
            cb("[FlightFinder] Stage 1")
            _t.sleep(0.75)
            return "ok"

        res = await live._run_with_progress_feedback("FlightFinder", slow_fn)
        assert res == "ok"
        assert "[FlightFinder] Stage 1" in logs
        assert cue_mock.call_count >= 1


@pytest.mark.asyncio
async def test_scrape_cards_on_page_scans_beyond_top_5_and_waits_for_return_transition():
    from unittest.mock import AsyncMock

    # 12 outbound cards (cheapest $1054 at index 10), then 8 returning cards (cheapest $1054 at index 7)
    out_raw = [
        {
            "idx": i,
            "aria": f"From {1200 + i} Canadian dollars. 1 stop flight with United. Leaves Ottawa at 5:00 PM and arrives Paris at 7:00 AM. Total duration 12 hr.",
            "txt": "",
            "has_link": True,
        }
        for i in range(12)
    ]
    out_raw[10]["aria"] = (
        "From 1054 Canadian dollars. 1 stop flight with Air Canada. "
        "Leaves Ottawa at 5:00 PM and arrives Paris at 7:00 AM. Total duration 12 hr."
    )

    ret_raw = [
        {
            "idx": i,
            "aria": f"From {1086 + i} Canadian dollars. 1 stop flight with Air Canada. Leaves Paris at 12:00 PM and arrives Ottawa at 3:00 PM. Total duration 12 hr.",
            "txt": "",
            "has_link": True,
        }
        for i in range(8)
    ]
    ret_raw[7]["aria"] = (
        "From 1054 Canadian dollars. 1 stop flight with Air Canada. "
        "Leaves Paris at 12:05 PM and arrives Ottawa at 1:40 AM. Total duration 19 hr 35 min."
    )

    state = {"phase": "out"}
    fake_cards = []
    for i in range(12):
        card = MagicMock()
        link = MagicMock()
        link.idx = i
        card.query_selector = AsyncMock(return_value=link)
        card.scroll_into_view_if_needed = AsyncMock()
        link_loc = MagicMock()
        link_loc.scroll_into_view_if_needed = AsyncMock()

        async def _do_click(**kwargs):
            state["phase"] = "ret"
            page.url = "https://www.google.ca/travel/flights?q=ret"

        link_loc.click = AsyncMock(side_effect=_do_click)
        card_loc = MagicMock()
        inner_loc = MagicMock()
        inner_loc.first = link_loc
        card_loc.locator = MagicMock(return_value=inner_loc)
        card._card_loc = card_loc
        fake_cards.append(card)

    page = MagicMock()
    page.url = "https://www.google.ca/travel/flights?q=out"
    page.goto = AsyncMock()
    page.query_selector_all = AsyncMock(side_effect=lambda sel: fake_cards if sel == "li.pIav2d" else [])
    page.query_selector = AsyncMock(return_value=None)
    page.inner_text = AsyncMock(side_effect=lambda _: "Returning flights" if state["phase"] == "ret" else "Departing flights")
    loc_group = MagicMock()
    loc_group.nth = MagicMock(side_effect=lambda idx: fake_cards[idx]._card_loc)
    page.locator = MagicMock(return_value=loc_group)

    async def fake_eval(script, arg=None):
        if "el.click()" in script:
            state["phase"] = "ret"
            page.url = "https://www.google.ca/travel/flights?q=ret"
            return None
        return ret_raw if state["phase"] == "ret" else out_raw

    page.evaluate = AsyncMock(side_effect=fake_eval)

    outbound, returning, _ = await ff._scrape_cards_on_page(
        page, origin="Ottawa", destination="CDG", date="2026-12-09", return_date="2026-12-23", trip_type="round_trip"
    )
    assert outbound[0]["price"] == "$1054"
    assert returning[0]["price"] == "$1054"


def test_flight_finder_structured_never_opens_host_browser_and_tracks_by_id(tmp_path, monkeypatch):
    cache_file = tmp_path / "last_flight_search.json"
    trackers_file = tmp_path / "flight_trackers.json"
    lock_file = tmp_path / ".flight_trackers.lock"
    monkeypatch.setattr(ff, "LAST_SEARCH_CACHE_PATH", cache_file)
    monkeypatch.setattr(ft, "TRACKERS_FILE", trackers_file)
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", lock_file)

    browser_calls = []
    monkeypatch.setattr(ff, "_open_url_in_browser", lambda u: browser_calls.append(u) or True)

    fake_scan = {
        "status": "success",
        "origin": "Ottawa",
        "destination": "Dubai",
        "trip_type": "round_trip",
        "window_start": "2026-12-09",
        "window_end": "2026-12-31",
        "currency": "CAD",
        "durations": [
            {
                "trip_days": 14,
                "daily_fares": {"2026-12-09": 1707},
                "price_min": 1707,
                "price_low_ceiling": 1950,
                "price_median": 1850,
                "price_max": 2400,
                "top_dates": [{"date": "2026-12-09", "return_date": "2026-12-23", "grid_price": 1707}],
                "verified_best": {
                    "date": "2026-12-09",
                    "return_date": "2026-12-23",
                    "price": "$1707",
                    "price_int": 1707,
                    "airline": "Qatar Airways",
                    "stops": 1,
                    "duration": "17 hr 20 min",
                    "separate_tickets": False,
                    "outbound": [{"airline": "Qatar Airways", "departure": "6:00 PM", "arrival": "8:00 PM", "duration": "17 hr 20 min", "stops": 1, "price": "$1707"}],
                    "returning": [{"airline": "Qatar Airways", "departure": "2:00 AM", "arrival": "11:00 AM", "duration": "18 hr", "stops": 1, "price": "$1707"}],
                    "page_url": "https://www.google.ca/travel/flights?q=ottawa+dubai",
                },
            }
        ],
    }
    monkeypatch.setattr(ff, "scan_flexible_range", lambda **kw: fake_scan)
    monkeypatch.setattr(ft, "scan_flexible_range", lambda **kw: fake_scan)
    monkeypatch.setattr(ft, "sync_price_drop_to_calendar", lambda **kw: (True, ""))

    res = ff.flight_finder_structured(
        {
            "origin": "Ottawa",
            "destination": "Dubai",
            "mode": "range",
            "search_month": "December 2026",
            "trip_type": "round_trip",
            "trip_days": 14,
            "open_browser": True,
        },
        allow_open_browser=False,
    )
    assert res["status"] == "ok"
    assert res["mode"] == "range"
    assert res["best_option"]["price"] == "$1707"
    assert res["page_url"].startswith("https://www.google.ca/travel/flights")
    assert browser_calls == []

    # Cached open_browser lookup with allow_open_browser=False also never opens browser
    cached_res = ff.flight_finder_structured({"mode": "open_browser"}, allow_open_browser=False)
    assert cached_res["status"] == "cached"
    assert cached_res["best_option"]["price"] == "$1707"
    assert browser_calls == []

    # Add flexible tracker, list structured, and cancel by ID
    add_res = ft.add_flight_tracker(
        origin="Ottawa",
        destination="Dubai",
        mode="flexible",
        search_month="December 2026",
        trip_type="round_trip",
        trip_days=14,
    )
    assert add_res["status"] == "success"
    tid = add_res["tracker"]["id"]

    listed = ft.list_flight_trackers_structured()
    assert len(listed) == 1
    assert listed[0]["id"] == tid
    assert listed[0]["lowest_seen_price"] == 1707

    cancel_res = ft.cancel_flight_tracker_by_id(tid)
    assert cancel_res["ok"] is True
    assert ft.list_flight_trackers_structured() == []


def test_city_airport_map_and_country_gateway_precedence():
    assert ff._normalize_location("Calgary") == ("YYC", None)
    assert ff._normalize_location("Ottawa") == ("YOW", None)
    code, note = ff._normalize_location("Nepal")
    assert code == "KTM"
    assert note is not None and "KTM" in note
    assert ff._normalize_location("YYC") == ("YYC", None)
    assert ff._normalize_location("yyc") == ("YYC", None)


def test_format_exception_never_blank_for_timeouts():
    import concurrent.futures

    for err in (TimeoutError(), concurrent.futures.TimeoutError(), asyncio.TimeoutError()):
        formatted = ff._format_exception(err)
        assert formatted.strip() != ""
        assert "timed out" in formatted.lower()

    redacted = ff._format_exception(RuntimeError("failed api_key=test-serpapi-key-xyz Bearer test-serpapi-key-xyz"))
    assert "test-serpapi-key-xyz" not in redacted
    assert "[REDACTED]" in redacted


@pytest.mark.asyncio
async def test_wait_for_flight_cards_fast_fails_on_sgsync_and_empty_landing(monkeypatch):
    from unittest.mock import AsyncMock

    async def _fast_sleep(_secs):
        return None

    monkeypatch.setattr(ff.asyncio, "sleep", _fast_sleep)

    # 1. /sgsync gate URL fast-fails immediately
    page_gate = MagicMock()
    page_gate.url = "https://www.google.com/sgsync?foo=1"
    page_gate.query_selector = AsyncMock(return_value=None)
    page_gate.query_selector_all = AsyncMock(return_value=[])
    with pytest.raises(RuntimeError, match="verification gate"):
        await ff._wait_for_flight_cards(page_gate, timeout=10, label="test gate")

    # 2. Bare landing page without q= or tfs= fast-fails after initial retries
    page_empty = MagicMock()
    page_empty.url = "https://www.google.ca/travel/flights"
    page_empty.query_selector = AsyncMock(return_value=None)
    page_empty.query_selector_all = AsyncMock(return_value=[])
    page_empty.inner_text = AsyncMock(return_value="Explore\nWhere to?\nFlights")
    with pytest.raises(RuntimeError, match="empty landing page"):
        await ff._wait_for_flight_cards(page_empty, timeout=10, label="test empty landing")


def test_provider_dispatch_primary_and_opt_in_playwright_fallback(monkeypatch):
    from actions.flight_providers import FlightAuthError, FlightQuotaExceededError

    monkeypatch.setattr(ff, "get_serpapi_key", lambda: "test-serpapi-key-xyz")

    # Primary SerpApi dispatch succeeds
    class _SuccessProvider:
        def __init__(self, api_key):
            self.api_key = api_key

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def search_exact(self, **kw):
            return (
                [{"airline": "Qatar Airways", "price": "$1200", "stops": 1}],
                [],
                "https://www.google.com/travel/flights?tfs=ok",
                None,
            )

        def scan_range(self, **kw):
            return {"status": "success", "durations": [], "origin": kw["origin"], "destination": kw["destination"]}

    monkeypatch.setattr(ff, "SerpApiFlightProvider", _SuccessProvider)
    monkeypatch.setattr(ff, "get_serpapi_settings", lambda: {"allow_playwright_fallback": False})
    monkeypatch.setattr(ff, "scrape_flights_headless", lambda **kw: (_ for _ in ()).throw(AssertionError("Should not fallback")))

    out, _, _, _ = ff.search_flights("Calgary", "Nepal", "2027-09-01", trip_type="one_way")
    assert out[0]["airline"] == "Qatar Airways"
    scan_res = ff.scan_flexible_range("Calgary", "Nepal", "2027-09-01", "2027-09-30", [14])
    assert scan_res["provider"] == "serpapi"

    # Quota/Auth errors re-raise when allow_playwright_fallback is False
    class _FailingProvider(_SuccessProvider):
        def search_exact(self, **kw):
            raise FlightQuotaExceededError("Monthly quota reached")

        def scan_range(self, **kw):
            raise FlightAuthError("Invalid key")

    monkeypatch.setattr(ff, "SerpApiFlightProvider", _FailingProvider)
    with pytest.raises(FlightQuotaExceededError):
        ff.search_flights("Calgary", "Nepal", "2027-09-01", trip_type="one_way")
    with pytest.raises(FlightAuthError):
        ff.scan_flexible_range("Calgary", "Nepal", "2027-09-01", "2027-09-30", [14])

    # Opt-in allow_playwright_fallback=True falls back to Playwright
    monkeypatch.setattr(ff, "get_serpapi_settings", lambda: {"allow_playwright_fallback": True})
    monkeypatch.setattr(
        ff,
        "scrape_flights_headless",
        lambda **kw: ([{"airline": "PlaywrightAir", "price": "$1300", "stops": 1}], [], "https://www.google.ca/travel/flights?q=pw"),
    )
    monkeypatch.setattr(
        ff,
        "scan_flexible_range_headless",
        lambda **kw: {"status": "success", "durations": [], "origin": kw["origin"], "destination": kw["destination"]},
    )

    out_fb, _, _, _ = ff.search_flights("Calgary", "Nepal", "2027-09-01", trip_type="one_way")
    assert out_fb[0]["airline"] == "PlaywrightAir"
    scan_fb = ff.scan_flexible_range("Calgary", "Nepal", "2027-09-01", "2027-09-30", [14])
    assert scan_fb["provider"] == "playwright"


def test_cancel_flight_tracker_matches_legacy_city_and_iata(tmp_path, monkeypatch):
    trackers_path = tmp_path / "flight_trackers.json"
    monkeypatch.setattr(ft, "TRACKERS_FILE", trackers_path)
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", tmp_path / ".flight_trackers.lock")
    monkeypatch.setattr(ft, "_delete_tracker_calendar_event", lambda t: None)

    future_exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%dT23:59:59")
    trackers_path.write_text(
        json.dumps({
            "trackers": [
                {
                    "id": "ft_leg_city",
                    "status": "ACTIVE",
                    "created_at": "2026-12-01T10:00:00",
                    "expires_at": future_exp,
                    "origin": "Calgary",
                    "destination": "Nepal",
                    "date": "2027-09-01",
                    "baseline_price": 1500,
                    "lowest_seen_price": 1500,
                    "history": [],
                },
                {
                    "id": "ft_iata",
                    "status": "ACTIVE",
                    "created_at": "2026-12-02T10:00:00",
                    "expires_at": future_exp,
                    "origin": "YOW",
                    "destination": "DXB",
                    "date": "2027-09-10",
                    "baseline_price": 1400,
                    "lowest_seen_price": 1400,
                    "history": [],
                },
            ]
        })
    )

    msg1 = ft.cancel_flight_tracker(origin="YYC", destination="KTM")
    assert "Calgary to Nepal" in msg1
    remaining = ft.list_flight_trackers_structured()
    assert [t["id"] for t in remaining] == ["ft_iata"]

    msg2 = ft.cancel_flight_tracker(origin="Ottawa", destination="Dubai")
    assert "YOW to DXB" in msg2
    assert ft.list_flight_trackers_structured() == []


def test_finder_and_tracker_bug_fix_regressions(tmp_path, monkeypatch):
    # 1. _price_to_int handles floats and decimal strings cleanly
    assert ft._price_to_int(450.0) == 450
    assert ft._price_to_int("$1,234.50") == 1234

    # 2. Option parsing handles non-numeric strings, "false" booleans, and cabin aliases
    opts = ff._parse_common_flight_options({
        "passengers": "2 adults",
        "carry_on": "invalid",
        "checked_bags": "-3",
        "cabin": "premium economy",
        "save": "false",
    })
    assert opts["passengers"] == 1
    assert opts["carry_on"] == 0
    assert opts["checked_bags"] == 0
    assert opts["cabin"] == "premium"
    assert opts["save"] is False

    # 3. Same-airport rejection across normalized country/city aliases
    same_res = ff.flight_finder_structured({
        "origin": "Nepal",
        "destination": "Kathmandu",
        "date": "2027-09-01",
    })
    assert same_res["status"] == "error"
    assert "same airport" in same_res["summary"].lower()

    # 4. Flexible non-drop poll preserves best_date and failed verification skips alert
    trackers_file = tmp_path / "flight_trackers.json"
    monkeypatch.setattr(ft, "TRACKERS_FILE", trackers_file)
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", tmp_path / ".flight_trackers.lock")
    monkeypatch.setattr(ft, "sync_price_drop_to_calendar", lambda **kw: (True, ""))
    monkeypatch.setattr(ft, "_send_desktop_notification", lambda *a: None)

    future_exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%dT23:59:59")
    trackers_file.write_text(json.dumps({
        "trackers": [{
            "id": "ft_flex_keep",
            "status": "ACTIVE",
            "mode": "flexible",
            "trip_type": "round_trip",
            "created_at": "2026-12-01T10:00:00",
            "expires_at": future_exp,
            "origin": "YYC",
            "destination": "KTM",
            "date": "2027-09-05",
            "return_date": "2027-09-19",
            "window_start": "2027-09-01",
            "window_end": "2027-09-30",
            "trip_days": 14,
            "best_date": "2027-09-05",
            "best_return_date": "2027-09-19",
            "baseline_price": 1500,
            "lowest_seen_price": 1500,
            "currency": "CAD",
            "best_airline": "Qatar Airways",
            "history": [],
        }]
    }))

    monkeypatch.setattr(ft, "scan_flexible_range", lambda **kw: {
        "status": "success",
        "durations": [{
            "price_min": 1650,
            "price_low_ceiling": 1800,
            "verified_best": {"date": "2027-09-12", "return_date": "2027-09-26", "price_int": 1650, "airline": ""},
        }],
    })
    assert ft.poll_tracker(ft.get_active_trackers()[0]) is None
    kept = ft.get_active_trackers()[0]
    assert kept["best_date"] == "2027-09-05"
    assert kept["lowest_seen_price"] == 1500

    # Single-query flexible poll uses calendar scan directly without calling search_flights, even on price drop
    monkeypatch.setattr(ft, "scan_flexible_range", lambda **kw: {
        "status": "success",
        "durations": [{
            "price_min": 1200,
            "price_low_ceiling": 1400,
            "verified_best": {"date": "2027-09-10", "return_date": "2027-09-24", "price_int": 1200, "airline": ""},
        }],
    })
    monkeypatch.setattr(
        ft,
        "search_flights",
        lambda **kw: (_ for _ in ()).throw(AssertionError("search_flights must not be called in flexible poll")),
    )
    dip_alert = ft.poll_tracker(ft.get_active_trackers()[0])
    assert dip_alert is not None
    assert dip_alert["new_price"] == 1200
    assert dip_alert["best_date"] == "2027-09-10"

    # Empty flexible scan skips alert cleanly
    monkeypatch.setattr(ft, "scan_flexible_range", lambda **kw: {"status": "empty", "durations": []})
    assert ft.poll_tracker(ft.get_active_trackers()[0]) is None

    # 5. cancel_flight_tracker handles None safely without AttributeError
    assert "Stopped flight tracking" in ft.cancel_flight_tracker(origin=None, destination="KTM")


def test_tracker_3range_preferred_window_single_query_and_backward_compat(tmp_path, monkeypatch):
    trackers_path = tmp_path / "flight_trackers.json"
    monkeypatch.setattr(ft, "TRACKERS_FILE", trackers_path)
    monkeypatch.setattr(ft, "TRACKERS_LOCK_FILE", tmp_path / ".flight_trackers.lock")
    monkeypatch.setattr(ft, "sync_price_drop_to_calendar", lambda **kw: (True, ""))
    monkeypatch.setattr(ft, "_send_desktop_notification", lambda *a: None)
    monkeypatch.setattr(
        ft,
        "search_flights",
        lambda **kw: (_ for _ in ()).throw(AssertionError("search_flights must not run for flexible tracker")),
    )

    # 1. _format_price_ranges_summary handles prices, single-price, N/A, and preferred marker
    summary_txt = ft._format_price_ranges_summary(
        [
            {"bucket": "beginning", "label": "Beginning", "min_price": 1940, "max_price": 2010, "selected": False},
            {"bucket": "mid", "label": "Mid", "min_price": 1890, "max_price": 1985, "selected": True},
            {"bucket": "end", "label": "End", "min_price": None, "max_price": None, "selected": False},
        ],
        currency="CAD",
        preferred_window="mid",
    )
    assert "Beginning ($1940–$2010)" in summary_txt
    assert "Mid* ($1890–$1985)" in summary_txt
    assert "End (N/A)" in summary_txt
    assert summary_txt.endswith("CAD")

    # 2. Legacy tracker without new fields serializes safely with defaults
    legacy_serialized = ft.serialize_tracker({
        "id": "ft_old",
        "status": "ACTIVE",
        "origin": "YOW",
        "destination": "DXB",
        "date": "2027-09-01",
    })
    assert legacy_serialized["preferred_window"] is None
    assert legacy_serialized["price_ranges"] == []
    assert legacy_serialized["discounts"] == []

    # 3. add_flight_tracker with preferred_window uses verify_best=False, selects mid bucket, persists 3 ranges & discounts
    seen_scan_calls = []

    def fake_scan(**kw):
        seen_scan_calls.append(dict(kw))
        daily = {
            "2027-09-03": 1600,
            "2027-09-14": 1520,
            "2027-09-25": 1710,
        }
        if len(seen_scan_calls) > 1:
            daily["2027-09-14"] = 1380
        ranges = ft._compute_price_ranges_safe(
            daily,
            kw["window_start"],
            kw["window_end"],
            trip_days=14,
            preferred_window=kw.get("preferred_window"),
        )
        sel = next((b for b in ranges if b.get("selected") and b.get("best_date")), ranges[0])
        return {
            "status": "success",
            "provider": "serpapi",
            "origin": kw["origin"],
            "destination": kw["destination"],
            "trip_type": "round_trip",
            "window_start": kw["window_start"],
            "window_end": kw["window_end"],
            "currency": "CAD",
            "durations": [{
                "trip_days": 14,
                "daily_fares": daily,
                "price_min": min(daily.values()),
                "price_low_ceiling": 1600,
                "price_median": 1600,
                "price_max": 1710,
                "price_ranges": ranges,
                "verified_best": {
                    "date": sel["best_date"],
                    "return_date": sel["best_return_date"],
                    "price": f"${sel['min_price']}",
                    "price_int": sel["min_price"],
                    "airline": "Qatar Airways",
                    "outbound": [],
                    "returning": [],
                    "page_url": "https://www.google.ca/travel/flights?q=mid",
                },
            }],
        }

    monkeypatch.setattr(ft, "scan_flexible_range", fake_scan)
    created = ft.add_flight_tracker(
        origin="Calgary",
        destination="Nepal",
        mode="flexible",
        search_month="September 2027",
        trip_days=14,
        preferred_window="mid",
    )
    assert created["status"] == "success"
    assert seen_scan_calls[0]["verify_best"] is False
    assert seen_scan_calls[0]["preferred_window"] == "mid"
    trk = created["tracker"]
    assert trk["preferred_window"] == "mid"
    assert trk["best_date"] == "2027-09-14"
    assert trk["baseline_price"] == 1520
    assert len(trk["price_ranges"]) == 3
    assert any(b["bucket"] == "mid" and b["selected"] is True for b in trk["price_ranges"])
    assert any(d["carrier"] == "Qatar Airways" for d in trk["discounts"])
    assert "mid" in created["message"].lower()
    assert "$1520" in created["message"]

    # list_flight_trackers includes preferred_window and 3-range summary
    listed_txt = ft.list_flight_trackers()
    assert "preferred: mid" in listed_txt
    assert "Mid" in listed_txt

    # 4. Flexible poll calls scan_flexible_range once with verify_best=False & preferred_window, and emits full alert_info
    alert = ft.poll_tracker(ft.get_active_trackers()[0], is_poll=True)
    assert len(seen_scan_calls) == 2
    assert seen_scan_calls[1]["verify_best"] is False
    assert seen_scan_calls[1]["preferred_window"] == "mid"
    assert alert is not None
    assert alert["new_price"] == 1380
    assert alert["preferred_window"] == "mid"
    assert alert["currency"] == "CAD"
    assert len(alert["price_ranges"]) == 3
    assert any(d["carrier"] == "Qatar Airways" for d in alert["discounts"])
